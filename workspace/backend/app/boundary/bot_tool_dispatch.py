"""Dispatch run-reference tools and MCP requests through the bot tool entries."""

import asyncio
import re
import time
from dataclasses import replace
from typing import Optional

from app.boundary.issue_tools import call_issue_tool
from app.boundary.approvals import call_approval_tool
from app.boundary.bot_change_tools import call_file_tool, call_knowledge_tool
from app.boundary.bot_resource_access import attachments_for_post
from app.boundary.conversations import conversation_reads, file_context_for, knowledge_context_for
from app.business.conversations import DirectHistory, RoomHistory, SnapshotHistory
from app.models import CloudAgentConfig, WorkspaceMember
from app.services import bot_approvals, bot_context, bot_files, bot_issues, bot_knowledge, bot_post, bot_rooms
from app.services import dots_agent as dots
from app.services import grokbot_agent as grok
from app.services.bot_paging import InvalidCursor, Page
from app.services.event_store import EventStore, ReceiptId, Service

_PROTOCOL_VERSION = "2025-06-18"
_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def protocol_version(asked: object) -> str:
    return asked if isinstance(asked, str) and _VERSION_RE.match(asked) else _PROTOCOL_VERSION


def call_run_tool(db, reference: str, name: str, args: dict) -> dict:
    """A tool for the run a reference names, if it is fresh and its bot is still in the team."""
    fields = grok._unsign(bot_issues.RUN_PURPOSE, reference if isinstance(reference, str) else "", bot_issues.RUN_AGE)
    if not fields or not isinstance(fields.get("c"), str) or name not in (
            bot_issues.NAMES | bot_rooms.NAMES | bot_knowledge.NAMES | bot_approvals.NAMES | bot_files.NAMES):
        return bot_issues.tool_text("This reference has expired or the tool is unknown. Ask again in the thread.", error=True)
    cfg = db.get(CloudAgentConfig, fields.get("a"))
    member = db.get(WorkspaceMember, (str(cfg.workspace_id), cfg.agent_name)) if cfg else None
    if cfg is None or member is None or member.status == "removed":
        return bot_issues.tool_text("This bot is no longer in the team.", error=True)
    args = args if isinstance(args, dict) else {}
    if name in bot_rooms.NAMES:
        return bot_rooms.call(db, name, cfg, fields, args)
    if name in bot_approvals.NAMES:
        return call_approval_tool(db, name, cfg, fields, args)
    if name in bot_knowledge.NAMES:
        # Run from a threadpool route (app/routers/bot_tools.py), so it may own an event loop.
        return asyncio.run(call_knowledge_tool(db, name, cfg, member.owner_email, args))
    if name in bot_files.NAMES:
        # The answer reaches the bot as text only, so a photo is not sent as an image.
        return asyncio.run(call_file_tool(db, name, cfg, fields, args, member.owner_email, images=False))
    return call_issue_tool(db, cfg.workspace_id, cfg.agent_name, name, args,
                           room=fields.get("c") or "", asker=fields.get("s") or "")


def _read_thread(db, cfg, fields, args):
    from fastapi import HTTPException

    from app.services.room_roster import safe_room_note
    from app.services.thread_collaboration import instructions_for
    from app.services.virtual_rooms import is_virtual_target

    target, source = fields["c"], fields.get("s")
    if is_virtual_target(target):
        tail = ("A reply here goes to your DM with the owner. "
                f"Call workspace_post_reply with {grok.pass_back(cfg, fields)} and useful text, or exactly NO_REPLY if none is needed.")
        return bot_rooms.read_assistant_room(db, cfg, target.removeprefix("channel/"), {"cursor": args.get("cursor")}, tail=tail)

    until_id = args.get("until_id")
    if until_id is not None and not isinstance(until_id, str):
        raise HTTPException(400, "until_id must be a message id string.")
    scope = ("thread", cfg.workspace_id, cfg.agent_name, target, source, fields.get("e"))
    if until_id is not None:
        scope += (until_id,)
    page = Page.open(args, *scope, snapshot=int(time.time() * 1000) + 1)
    store = EventStore(db, cfg.workspace_id, Service())
    trigger = store.get_events(ReceiptId(fields["e"])).get(fields["e"]) if fields.get("e") else None
    reaction = fields.get("r") if isinstance(fields.get("r"), str) else ""
    window = SnapshotHistory(page.snapshot, 0, 0, trigger.id if trigger and not reaction else None)
    history = None
    if target.startswith("channel/"):
        history = RoomHistory(target.removeprefix("channel/"), window)
    elif source and target != source:
        history = DirectHistory(source, target, window)
    anchor = None
    if until_id is not None and history is not None and "\x00" not in until_id:
        with conversation_reads(db, cfg.workspace_id) as reads:
            anchor = reads.history_anchor(history, until_id)
        if anchor is not None:
            history = replace(history, window=replace(window, after=anchor))
    files = file_context_for(db, cfg, fields) if trigger is not None and not reaction else ""
    room = None
    if trigger is not None:
        sender, stamp = (source, {"acting_for": (source or "").removeprefix("human:")}) \
            if reaction else (trigger.source, trigger.metadata_)
        room = safe_room_note(db, cfg.workspace_id, target, cfg.agent_name, sender, stamp)
    room_rules = instructions_for(db, cfg.workspace_id, target, cfg.agent_name)
    knowledge = ""
    if reaction or trigger is not None or anchor is not None:
        content = (trigger.payload or {}).get("content", "") if trigger is not None else ""
        knowledge = knowledge_context_for(db, cfg.workspace_id, cfg.agent_name, content, titles_only=anchor is not None)
    return grok.thread_text(db, cfg, fields, page, trigger, reaction=reaction, files_note=files,
                             notes=(room, room_rules, knowledge), history=history,
                             unknown_until_id=until_id if anchor is None else None)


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
        return await grok.post_text(db, cfg, fields, args.get("text"), args.get("files"), owner,
                                    read_attachments=attachments_for_post)
    if name in bot_issues.NAMES:
        return call_issue_tool(db, cfg.workspace_id, cfg.agent_name, name, args,
                           room=fields.get("c") or "", asker=fields.get("s") or "")
    if name in bot_files.NAMES:
        return await call_file_tool(db, name, cfg, fields, args, owner)
    if name in bot_rooms.NAMES:
        return bot_rooms.call(db, name, cfg, fields, args)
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
            return grok._rpc_result(msg_id, await bot_post.call(db, name, link, grok.GROKBOT_PROVIDER, args, grok._reference,
                                                                read_attachments=attachments_for_post))
        if name in grok.CONTEXT_TOOLS:
            found, problem = bot_context.resolve(db, link, grok.GROKBOT_PROVIDER, name, args, grok._reference)
            if not found:
                return grok._rpc_result(msg_id, grok._tool_text(problem, error=True))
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
            found, problem = bot_context.resolve(db, link, dots.DOTS_PROVIDER, name, args, dots._reference)
            if not found:
                return grok._rpc_result(msg_id, grok._tool_text(problem, error=True))
            return grok._rpc_result(msg_id, await call_context_tool(db, name, *found, link.owner, args))
        if name in bot_post.NAMES:
            return grok._rpc_result(msg_id, await bot_post.call(db, name, link, dots.DOTS_PROVIDER, args, dots._reference,
                                                                read_attachments=attachments_for_post))
        return grok._rpc_error(msg_id, -32602, f"Unknown tool: {name}")
    return grok._rpc_error(msg_id, -32601, f"Method not found: {method}")
