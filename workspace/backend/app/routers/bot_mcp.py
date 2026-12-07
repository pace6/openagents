# -*- coding: utf-8 -*-
"""
POST /v1/mcp/bot: the Workspace's tools over MCP for a bot run we start
(Pixel Bot, through its gateway), with the run's token as the credential.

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
  tools/call                      Authorization: Bearer <run token>

workspace_post_reply posts in the run's room, in reply to its message, with
files; the run's own answer is then not posted again
(hermes_agent.deliver_answer). Streamable HTTP in its stateless form, as the
Grok server: one JSON-RPC message per POST, JSON answers, no event stream.
"""

import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.boundary.bot_resource_access import attachments_for_post
from app.boundary.bot_tool_dispatch import call_run_tool, protocol_version
from app.database import get_db
from app.models import CloudAgentConfig, WorkspaceMember
from app.routers.grokbot import _origin_ok
from app.services import bot_approvals, bot_files, bot_issues, bot_knowledge, bot_rooms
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


# The tools /v1/bot-tools serves (call_run_tool), plus the reply.
TOOLS = [_REPLY] + _without_reference(
    bot_files.TOOLS + bot_rooms.TOOLS + bot_knowledge.TOOLS + bot_issues.TOOLS + bot_approvals.TOOLS)
_BY_REFERENCE = bot_files.NAMES | bot_rooms.NAMES | bot_knowledge.NAMES | bot_issues.NAMES | bot_approvals.NAMES

_INSTRUCTIONS = (
    "Erawan Workspace is a team's chat. These tools act for the message your run answers, in its room: "
    "workspace_post_reply posts your answer there with files; the others reach the team's Files, rooms, "
    "knowledge base, issues and approvals with your rights."
)


def _run(db, authorization: Optional[str]):
    """(token, agent config, member, fields) for a live run's token, else None."""
    token = (authorization or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    fields = grok._unsign(bot_issues.RUN_PURPOSE, token, bot_issues.RUN_AGE) if token else None
    if not fields or not isinstance(fields.get("c"), str):
        return None
    cfg = db.get(CloudAgentConfig, fields.get("a"))
    member = db.get(WorkspaceMember, (str(cfg.workspace_id), cfg.agent_name)) if cfg else None
    if cfg is None or member is None or member.status == "removed":
        return None
    return token, cfg, member, fields


async def _handle(db, authorization: Optional[str], message) -> Optional[dict]:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return grok._rpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid request")
    if "id" not in message:
        return None
    msg_id, method = message.get("id"), message["method"]
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        version = protocol_version(asked)
        return grok._rpc_result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "erawan-workspace", "title": grok.PLUGIN_NAME, "version": "1"},
            "instructions": _INSTRUCTIONS,
        })
    if method == "ping":
        return grok._rpc_result(msg_id, {})
    if method == "tools/list":
        return grok._rpc_result(msg_id, {"tools": TOOLS})
    if method != "tools/call":
        return grok._rpc_error(msg_id, -32601, f"Method not found: {method}")
    name = params.get("name")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    args = {k: v for k, v in args.items() if k != "reference"}
    if name != _REPLY["name"] and name not in _BY_REFERENCE:
        return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
    run = _run(db, authorization)
    if run is None:
        return grok._rpc_result(msg_id, grok._tool_text(
            "This run's token has expired or is not one: answer in your reply instead.", error=True))
    token, cfg, member, fields = run
    if name == _REPLY["name"]:
        return grok._rpc_result(msg_id, await grok.post_text(
            db, cfg, fields, args.get("text"), args.get("files"), grok._owner(member.owner_email),
            read_attachments=attachments_for_post,
        ))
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
