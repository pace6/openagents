# -*- coding: utf-8 -*-
"""
POST /v1/mcp/bot: the Workspace's tools over MCP for a bot run we start
(Pixel Bot, through its gateway), with the run's token as the credential, or for a paired bot at any time,
with its own token (pbt_…, business/bot_routines.py; #190).

Grok Bot (/v1/mcp/grok) and ChatGPT dots (/v1/mcp/dots/{key}) reach the same
tools with a connection key and pass a wake's reference in every call. A run
of ours already has a signed reference for its room and message
(bot_issues.run_reference), so here it is the bearer token, and the tools
take no reference argument. The gateway opts in with "mcp": true in its
capabilities and gets the URL and token in each run's start
(hermes_agent._run); without that it keeps /v1/bot-tools.

  initialize, ping, tools/list    answered without a token: the gateway's
                                  bot lists its tools when it starts, with no
                                  run going, and the list holds no data
  tools/call                      Authorization: Bearer <run token>, or
                                  Bearer <pbt_ token>: no run is needed, so
                                  the tools that act in a room also take the
                                  room, message or person they mean

workspace_post_reply posts in the run's room, in reply to its message, with
files; the run's own answer is then not posted again
(hermes_agent.deliver_answer). Streamable HTTP in its stateless form, as the
Grok server: one JSON-RPC message per POST, JSON answers, no event stream.
"""

import json
import logging
from dataclasses import replace
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.boundary.bot_post_tools import reply_to_tool_message, resolve_free_context, run_post_tool
from app.boundary.bot_routines import bot_request
from app.boundary.bot_tool_dispatch import call_context_tool, call_run_tool, protocol_version, resolve_run_bot
from app.business.bot_posts import BotPostReceipt
from app.business.bot_routines import BotRoutineRejected, is_bot_token
from app.business.bot_tools import BotToolActor
from app.database import get_db
from app.routers.grokbot import _origin_ok
from app.services import bot_approvals, bot_files, bot_issues, bot_knowledge, bot_post, bot_rooms, reply_rule
from app.services import grokbot_agent as grok

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Bot MCP"])

MCP_PATH = "/v1/mcp/bot"

_REPLY = {
    "name": "workspace_post_reply",
    "description": (
        "Post your answer in this message's thread, under your name, once: its text and any files "
        "(file_ids or paths in Files; save a new file with workspace_upload_file first). Your run's final "
        "answer is then not posted. Limit: 16,000 characters. Split longer answers or attach a file."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Your answer, in Markdown. May be empty when files are given."},
            "files": bot_files.ATTACH,
        },
        "additionalProperties": False,
    },
}


def _without_reference(tools: list) -> list:
    out = []
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        props = schema.get("properties") or {}
        out.append({**tool, "inputSchema": {
            **schema,
            "properties": {k: v for k, v in props.items() if k != "reference"},
            "required": [r for r in schema.get("required") or [] if r != "reference"],
        }})
    return out


def _without_bot(tools: list) -> list:
    """The token names the bot, so the tools do not ask for it."""
    return [{**tool, "inputSchema": {**tool["inputSchema"], "properties": {
        k: v for k, v in tool["inputSchema"]["properties"].items() if k != "bot"}}} for tool in tools]


# The tools /v1/bot-tools serves (call_run_tool), plus the reply and the bot's own posts.
TOOLS = [_REPLY] + _without_reference(
    bot_files.TOOLS + bot_rooms.TOOLS + bot_knowledge.TOOLS + bot_issues.TOOLS + bot_approvals.TOOLS
    + _without_bot(bot_post.TOOLS))
_BY_REFERENCE = bot_files.NAMES | bot_rooms.NAMES | bot_knowledge.NAMES | bot_issues.NAMES | bot_approvals.NAMES

# A paired bot's: every tool names where it acts, as Grok Bot's and the dots' do without a wake.
_CONTEXT_TOOLS = [tool for tool in grok._TOOLS if tool["name"] in grok.CONTEXT_TOOLS | bot_post.NAMES]
PAIRED_TOOLS = _without_bot(_without_reference(_CONTEXT_TOOLS))
_PAIRED_NAMES = {tool["name"] for tool in PAIRED_TOOLS}

_INSTRUCTIONS = (
    "Erawan Workspace is a team's chat. These tools act for the message your run answers, in its room: "
    "workspace_post_reply posts your answer there with files; the others reach the team's Files, rooms, "
    "knowledge base, issues and approvals with your rights. "
    + reply_rule.START
)
_PAIRED_INSTRUCTIONS = (
    "Erawan Workspace is a team's chat. These tools act as you, with your rights, with no message to answer: each "
    "takes the room (workspace_list_rooms), or the message (its id, from workspace_read_room), it is for. "
    + reply_rule.START + " workspace_read_thread with person reads your direct chat with them."
)


def _bearer(authorization: Optional[str]) -> str:
    token = (authorization or "").strip()
    return token[7:].strip() if token.lower().startswith("bearer ") else token


async def _call_paired(db, token: str, name: str, args: dict) -> dict:
    """A tool for the paired bot the token belongs to, while its link stands (BotRoutineOperations.bot)."""
    try:
        with bot_request(db, f"Bearer {token}") as (_, link):
            bot = BotToolActor(f"link:{link.agent_name}", link.workspace, link.agent_name, grok._owner(link.owner_email))
    except BotRoutineRejected as exc:
        return grok._tool_text(f"This bot's token is not accepted: {exc}.", error=True)
    if name in bot_post.NAMES:
        return await run_post_tool(db, name, bot, args)
    found = resolve_free_context(db, bot, name, args)
    if isinstance(found, BotPostReceipt):
        return grok._tool_text(found.text, error=found.error)
    found[1]["own_token"] = True
    return await call_context_tool(db, name, *found, bot.owner_email, args)


def _run(db, authorization: Optional[str]):
    """(token, bot, fields) for a live run's token, else None."""
    token = _bearer(authorization)
    fields = grok._unsign(bot_issues.RUN_PURPOSE, token, bot_issues.RUN_AGE) if token else None
    if not fields or not isinstance(fields.get("c"), str):
        return None
    bot = resolve_run_bot(db, fields.get("a"))
    if bot is None:
        return None
    return token, bot, fields


async def _handle(db, authorization: Optional[str], message) -> Optional[dict]:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return grok._rpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid request")
    if "id" not in message:
        return None
    msg_id, method = message.get("id"), message["method"]
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    paired = is_bot_token(_bearer(authorization))
    if method == "initialize":
        asked = params.get("protocolVersion")
        version = protocol_version(asked)
        return grok._rpc_result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "erawan-workspace", "title": grok.PLUGIN_NAME, "version": "1"},
            "instructions": _PAIRED_INSTRUCTIONS if paired else _INSTRUCTIONS,
        })
    if method == "ping":
        return grok._rpc_result(msg_id, {})
    if method == "tools/list":
        return grok._rpc_result(msg_id, {"tools": PAIRED_TOOLS if paired else TOOLS})
    if method != "tools/call":
        return grok._rpc_error(msg_id, -32601, f"Method not found: {method}")
    name = params.get("name")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    args = {k: v for k, v in args.items() if k != "reference"}
    if paired:
        if name not in _PAIRED_NAMES:
            return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
        return grok._rpc_result(msg_id, await _call_paired(db, _bearer(authorization), name, args))
    if name != _REPLY["name"] and name not in _BY_REFERENCE | bot_post.NAMES:
        return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
    run = _run(db, authorization)
    if run is None:
        return grok._rpc_result(msg_id, grok._tool_text(
            "This run's token has expired or is not one: answer in your reply instead.", error=True))
    token, bot, fields = run
    if name == _REPLY["name"]:
        return grok._rpc_result(msg_id, await reply_to_tool_message(
            db, replace(bot, owner_email=grok._owner(bot.owner_email)), fields, args))
    if name in bot_post.NAMES:
        # A new message, not the run's answer. It carries the run's depth, so runs that answer each other end.
        return grok._rpc_result(msg_id, await run_post_tool(
            db, name, replace(bot, owner_email=grok._owner(bot.owner_email)), args, depth=int(fields.get("d") or 0)))
    # The same path as /v1/bot-tools: a sync call that runs its own event loop where it needs one.
    return grok._rpc_result(msg_id, await run_in_threadpool(call_run_tool, db, token, name, args))


@router.post("/mcp/bot")
async def bot_mcp(request: Request, db: Session = Depends(get_db)):
    if not _origin_ok(request):
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    try:
        body = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(grok._rpc_error(None, -32700, "Parse error"), status_code=400)
    authorization = request.headers.get("authorization")
    if isinstance(body, list):
        replies = [r for r in [await _handle(db, authorization, m) for m in body] if r is not None]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await _handle(db, authorization, body)
    return Response(status_code=202) if reply is None else JSONResponse(reply)


@router.get("/mcp/bot")
async def bot_mcp_stream():
    # Stateless server: no event stream to open.
    return Response(status_code=405, headers={"Allow": "POST"})
