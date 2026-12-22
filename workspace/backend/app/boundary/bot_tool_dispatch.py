"""Dispatch run-reference tools and MCP requests through the bot tool entries.

Signed HTTP tools, hosted MCP, Grok and Dots keep their own credential checks and wire replies. A wake
reference that fails verification is refused; it does not fall back to a free context. A tool call made
with a hosted run's reference records no provider contact, except a new post of the bot's own.
"""

import asyncio
import re
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Optional

from app.boundary.issue_tools import call_issue_tool
from app.boundary.approvals import call_approval_tool
from app.boundary.bot_change_tools import call_file_tool, call_knowledge_tool
from app.boundary.bot_post_tools import call_free_post_tool, reply_to_tool_message, resolve_context
from app.boundary.bot_rooms import call_room_tool, read_assistant_room
from app.boundary.conversations import conversation_reads, file_context_for, knowledge_context_for
from app.business.bot_tools import BotToolAccessPort, BotToolActor, ConnectorAccess
from app.business.bot_posts import BotPostReceipt
from app.services import bot_approvals, bot_files, bot_issues, bot_knowledge, bot_post, bot_rooms
from app.services import dots_agent as dots
from app.services import grokbot_agent as grok
from app.services.bot_paging import InvalidCursor, Page

_PROTOCOL_VERSION = "2025-06-18"
_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def protocol_version(asked: object) -> str:
    return asked if isinstance(asked, str) and _VERSION_RE.match(asked) else _PROTOCOL_VERSION


_tool_access: BotToolAccessPort
_tool_scope: Callable[..., AbstractContextManager]


def bind_bot_tool_access(access: BotToolAccessPort, open_scope: Callable[..., AbstractContextManager]) -> None:
    global _tool_access, _tool_scope
    _tool_access, _tool_scope = access, open_scope


def resolve_run_bot(db, configuration_id: str | None) -> BotToolActor | None:
    # The signed run names its configuration. The configuration names the Workspace.
    with _tool_scope(db, None):
        return _tool_access.resolve_run_bot(configuration_id)


def connector_tool_access(db, workspace_id: str, agent_name: str, token: str) -> ConnectorAccess:
    """The connector entry's check of a tool call. The connector entry accepts only the Issue tools."""
    with _tool_scope(db, workspace_id):
        return _tool_access.connector_access(workspace_id, agent_name, token)


def call_run_tool(db, reference: str, name: str, args: dict) -> dict:
    """A tool for the run a reference names, if it is fresh and its bot is still in the team."""
    fields = grok._unsign(bot_issues.RUN_PURPOSE, reference if isinstance(reference, str) else "", bot_issues.RUN_AGE)
    if not fields or not isinstance(fields.get("c"), str) or name not in (
            bot_issues.NAMES | bot_rooms.NAMES | bot_knowledge.NAMES | bot_approvals.NAMES | bot_files.NAMES):
        return bot_issues.tool_text("This reference has expired or the tool is unknown. Ask again in the thread.", error=True)
    cfg = resolve_run_bot(db, fields.get("a"))
    if cfg is None:
        return bot_issues.tool_text("This bot is no longer in the team.", error=True)
    args = args if isinstance(args, dict) else {}
    if name in bot_rooms.NAMES:
        return call_room_tool(db, name, cfg, fields, args)
    if name in bot_approvals.NAMES:
        return call_approval_tool(db, name, cfg, fields, args)
    if name in bot_knowledge.NAMES:
        # Run from a threadpool route (app/routers/bot_tools.py), so it may own an event loop.
        return asyncio.run(call_knowledge_tool(db, name, cfg, cfg.owner_email, args))
    if name in bot_files.NAMES:
        # The answer reaches the bot as text only, so a photo is not sent as an image.
        return asyncio.run(call_file_tool(db, name, cfg, fields, args, cfg.owner_email, images=False))
    return call_issue_tool(db, cfg.workspace_id, cfg.agent_name, name, args,
                           room=fields.get("c") or "", asker=fields.get("s") or "")


def _read_thread(db, cfg, fields, args):
    """The thread-history tool: applies the cursor to the planned history and formats it before the
    addressed message and its file note. A successful first page calls the provider's read
    acknowledgement.
    """
    from fastapi import HTTPException

    from app.services.room_roster import safe_room_note
    from app.services.thread_collaboration import instructions_for
    from app.services.virtual_rooms import is_virtual_target

    target, source = fields["c"], fields.get("s")
    if is_virtual_target(target):
        tail = ("A reply here goes to your DM with the owner. "
                f"Call workspace_post_reply with {grok.pass_back(cfg, fields)} and useful text, or exactly NO_REPLY if none is needed.")
        return read_assistant_room(db, cfg, target.removeprefix("channel/"), {"cursor": args.get("cursor")}, tail=tail)

    until_id = args.get("until_id")
    if until_id is not None and not isinstance(until_id, str):
        raise HTTPException(400, "until_id must be a message id string.")
    scope = ("thread", cfg.workspace_id, cfg.agent_name, target, source, fields.get("e"))
    scope_modes = ()
    if until_id is not None:
        scope += (until_id,)
        scope_modes = ("full", "newer-only")
    page = Page.open(args, *scope, snapshot=int(time.time() * 1000) + 1, scope_modes=scope_modes)
    reaction = fields.get("r") if isinstance(fields.get("r"), str) else ""
    with conversation_reads(db, cfg.workspace_id) as reads:
        thread = reads.plan_bot_thread(target, source, page.snapshot, fields.get("e"), reaction, until_id,
                                       fields.get("since") or 0)
    trigger, history = thread.addressed, thread.history
    if until_id is not None:
        page = page.with_resolved_scope(*scope, "newer-only" if history.after is not None else "full")
    files = file_context_for(db, cfg, fields) if trigger is not None and not reaction else ""
    room = None
    if trigger is not None:
        sender, stamp = (source, {"acting_for": (source or "").removeprefix("human:")}) \
            if reaction else (trigger.source, trigger.metadata)
        room = safe_room_note(db, cfg.workspace_id, target, cfg.agent_name, sender, stamp)
    room_rules = instructions_for(db, cfg.workspace_id, target, cfg.agent_name)
    knowledge = ""
    if reaction or trigger is not None or history.after is not None:
        content = (trigger.payload or {}).get("content", "") if trigger is not None else ""
        knowledge = knowledge_context_for(db, cfg.workspace_id, cfg.agent_name, content, titles_only=history.after is not None)
    return grok.thread_text(db, cfg, fields, page, trigger, reaction=reaction, files_note=files,
                             notes=(room, room_rules, knowledge), history=history)


async def call_context_tool(db, name: str, cfg, fields: dict, owner: str, args: dict) -> dict:
    """One of CONTEXT_TOOLS for the bot ``cfg`` in the room and message ``fields`` name (Grok Bot, ChatGPT dots)."""
    if name == "workspace_read_thread":
        from fastapi import HTTPException
        try:
            text = _read_thread(db, cfg, fields, args)
        except InvalidCursor as exc:
            return grok._tool_text(str(exc), error=True)
        except HTTPException as exc:
            return grok._tool_text(str(exc.detail), error=True)
        if not args.get("cursor"):
            grok.note_read(fields)
        return grok._tool_text(text)
    if name == "workspace_post_reply":
        return await reply_to_tool_message(db, cfg, fields, args)
    if name in bot_issues.NAMES:
        return call_issue_tool(db, cfg.workspace_id, cfg.agent_name, name, args,
                           room=fields.get("c") or "", asker=fields.get("s") or "")
    if name in bot_files.NAMES:
        return await call_file_tool(db, name, cfg, fields, args, owner)
    if name in bot_rooms.NAMES:
        return call_room_tool(db, name, cfg, fields, args)
    if name in bot_approvals.NAMES:
        return call_approval_tool(db, name, cfg, fields, args)
    return await call_knowledge_tool(db, name, cfg, owner, args)


async def handle_grok_message(db, link: grok.Link, message) -> Optional[dict]:
    """One JSON-RPC message from Grok Bot's plugin; None for a notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return grok._rpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid request")
    msg_id = message.get("id")
    method = message["method"]
    params = message.get("params") or {}
    if "id" not in message:
        return None
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        version = protocol_version(asked)
        return grok._rpc_result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "erawan-workspace", "title": grok.PLUGIN_NAME, "version": "1"},
            "instructions": grok._INSTRUCTIONS,
        })
    if method == "ping":
        return grok._rpc_result(msg_id, {})
    if method == "tools/list":
        return grok._rpc_result(msg_id, {"tools": grok._TOOLS})
    if method == "tools/call":
        name = params.get("name") if isinstance(params, dict) else None
        args = params.get("arguments") if isinstance(params, dict) else None
        args = args if isinstance(args, dict) else {}
        if name == "workspace_ack":
            return grok._rpc_result(msg_id, grok._ack(db, link, args.get("challenge")))
        if name in bot_post.NAMES:
            return grok._rpc_result(msg_id, await call_free_post_tool(db, name, link, grok.GROKBOT_PROVIDER, args,
                                                                    grok._reference))
        if name in grok.CONTEXT_TOOLS:
            found = resolve_context(db, link, grok.GROKBOT_PROVIDER, name, args, grok._reference)
            if isinstance(found, BotPostReceipt):
                return grok._rpc_result(msg_id, grok._tool_text(found.text, error=True))
            return grok._rpc_result(msg_id, await call_context_tool(db, name, *found, link.owner, args))
        return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
    return grok._rpc_error(msg_id, -32601, f"Method not found: {method}")


async def handle_dots_message(db, link: dots.Link, message) -> Optional[dict]:
    """One JSON-RPC message from the dot's plugin; None for a notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return grok._rpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid request")
    if "id" not in message:
        return None
    msg_id = message.get("id")
    method = message["method"]
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return grok._rpc_result(msg_id, {
            "protocolVersion": protocol_version(asked),
            "capabilities": {"tools": {"listChanged": False}, "events": {}},
            "serverInfo": {"name": "erawan-workspace", "title": dots.PLUGIN_NAME, "version": "1"},
            "instructions": dots._INSTRUCTIONS,
        })
    if method == "ping":
        return grok._rpc_result(msg_id, {})
    if method == "tools/list":
        return grok._rpc_result(msg_id, {"tools": dots._TOOLS})
    if method == "events/list":
        return grok._rpc_result(msg_id, {"events": dots._EVENTS, "nextCursor": None})
    if method == "events/subscribe":
        return await dots._subscribe(db, link, msg_id, params)
    if method == "events/unsubscribe":
        return dots._unsubscribe(db, link, msg_id, params)
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "workspace_ack":
            return grok._rpc_result(msg_id, dots._ack(db, link, args.get("challenge")))
        if name in grok.CONTEXT_TOOLS:
            found = resolve_context(db, link, dots.DOTS_PROVIDER, name, args, dots._reference)
            if isinstance(found, BotPostReceipt):
                return grok._rpc_result(msg_id, grok._tool_text(found.text, error=True))
            return grok._rpc_result(msg_id, await call_context_tool(db, name, *found, link.owner, args))
        if name in bot_post.NAMES:
            return grok._rpc_result(msg_id, await call_free_post_tool(db, name, link, dots.DOTS_PROVIDER, args,
                                                                    dots._reference))
        return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
    return grok._rpc_error(msg_id, -32601, f"Method not found: {method}")
