# -*- coding: utf-8 -*-
"""
Hermes Agent as a workspace agent: the room calls a Hermes API server.

A cloud agent whose provider is ``hermes`` is somebody's own Hermes Agent
(github.com/NousResearch/hermes-agent), running wherever its owner runs it.
The workspace holds its API server's address and key (base_url, api_key on
CloudAgentConfig) and, when the agent is addressed, starts a run there:

  POST {base}/v1/runs                 {"input": ...}  -> 202 {"run_id"}
  GET  {base}/v1/runs/{id}/events     SSE: message.delta, tool.*, approval.request,
                                      run.completed {output} / run.failed / run.cancelled
  GET  {base}/v1/runs/{id}            status and output, when the stream is lost
  POST {base}/v1/runs/{id}/approval   {"choice": "deny", "request_id"}
  POST {base}/v1/runs/{id}/stop

Unlike the OpenAI-compatible path every other cloud agent takes, this is the
whole agent — its tools, memory and skills — and a run is not cut off after
two minutes. One Hermes conversation per thread (X-Hermes-Session-Key), so
Hermes keeps its own history of the thread; each run carries only what other
people said since its last reply. Paperclip's hermes_gateway adapter talks to
Hermes the same way.

The runner below is shared: Pixel Bot (app/services/changbot_agent.py) is a
Hermes behind Erawan's gateway, which speaks the same runs protocol under its
own root and keeps approvals for the bot's owner.

Not yet: Hermes asking for approval is answered "deny" with a note in the
thread (the workspace's approvals are not wired to it), and progress is not
shown while it works.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from collections.abc import Awaitable, Callable
from typing import AsyncIterator, Optional

import httpx

from app.config import config
from app.infrastructure.agent_runtimes.bot_call import BOT_RULE, CONNECT_LIMIT, AgentRunError, Callee
from app.infrastructure.agent_runtimes.hermes import start_run
from app.services.event_store import (
    EventMatch,
    EventStore,
    ExactTarget,
    Latest,
    Order,
    POSTED,
    Projection,
    Service,
)

logger = logging.getLogger(__name__)

HERMES_PROVIDER = "hermes"

# A run may take as long as its owner's Hermes needs (browsing, code); this
# only stops one that never ends.
_RUN_TIMEOUT = float(os.environ.get("HERMES_RUN_TIMEOUT_SECONDS", "1800"))
# Silence on the event stream before falling back to polling the run.
_STREAM_IDLE = float(os.environ.get("HERMES_STREAM_IDLE_SECONDS", "120"))
# What other people said since the agent last spoke, at most.
_CONTEXT_CHARS = int(os.environ.get("HERMES_CONTEXT_CHARS", "12000"))

_TERMINAL = {"completed", "failed", "cancelled"}


@dataclass
class RunTarget:
    """Where a run goes and how it is spoken to.

    ``root`` is the prefix the runs live under ("{base}/v1" for a Hermes API
    server). ``session_in_body`` puts the thread's conversation key in the
    start request as ``session_key`` instead of Hermes' X-Hermes-Session-Key
    header. ``approvals`` is "deny" (answer for the owner, who is not here) or
    "owner" (somebody else answers; the room only waits).
    """
    root: str
    api_key: str
    label: str = "Hermes"
    session_in_body: bool = False
    approvals: str = "deny"
    headers: dict = field(default_factory=dict)
    # The bot has a tool of its own for the issue tools (Pixel Bot's
    # workspace_issue, through its gateway) and its computer cannot reach our
    # URL: the note names the tool only, never a URL to POST (bot_issues.run_note).
    issue_tool: bool = False
    # The far side words its refusals and failures for the room (the Pixel Bot
    # gateway, in Thai): show them as they are, without the room's own frame.
    own_errors: bool = False
    # Erawan's own platform (Pixel Bot, Erawan OPS) is told the room as data —
    # who asked and who is in it — so its side can decide whether to answer
    # (room_roster.room_facts). Never set for a third party's bot.
    room_facts: bool = False
    # A direct message counts as a room of two (the person and the bot) for the
    # far sides that judge who asks in a DM too (Erawan's ops door).
    dm_facts: bool = False
    room: Optional[dict] = None
    # The far side takes a message's files with the run when its capabilities
    # say "files" (the Pixel Bot gateway): photos go to the bot itself, which
    # looks at them, instead of only their names. ``run_files`` is this run's.
    files: bool = False
    run_files: Optional[list] = None
    # The far side takes the lines for the bot alone (room, knowledge, how to
    # open an issue, files' text) as "context" apart from "input" when its
    # capabilities say "context": true, so what it keeps and shows its owner as
    # the room's words is the room's words only (Pixel Team issue #27).
    context_apart: bool = False
    run_context: Optional[str] = None
    # The Workspace's tools over MCP for this run (routers/bot_mcp.py), when the
    # far side's capabilities say "mcp": true (the Pixel Bot gateway): the URL
    # and the run's token, sent with the run start as "mcp".
    run_mcp: Optional[dict] = None
    # Awaited with the run id once the far side took the run (RunHooks.started).
    on_started: Optional[object] = None
    # The bot this run is of, for the log.
    bot: Optional[str] = None


@dataclass(frozen=True)
class RunHooks:
    """The hosted run's frame (business/use_cases/run_hosted.py): `started` is awaited with
    the run id once the far side took the run; `finished` is called when the run
    ends, before its answer is posted."""
    started: Callable[[str], Awaitable[None]]
    finished: Callable[[], None]


def api_base(base_url: Optional[str]) -> str:
    """The API server root, whatever form the owner pasted: with or without
    a trailing slash or /v1."""
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


async def invoke_hermes_agent(db, workspace_id: str, event_data: dict, cloud_config, depth: int, *,
                              hooks: Optional[RunHooks] = None) -> None:
    """Run the addressed Hermes on the trigger message and post its answer."""
    base = api_base(cloud_config.base_url)
    if not base:
        raise ValueError("this Hermes agent has no API server address")
    target = RunTarget(root=f"{base}/v1", api_key=cloud_config.api_key)
    await invoke_run_agent(db, workspace_id, event_data, cloud_config, depth, target, hooks=hooks)


async def invoke_run_agent(db, workspace_id: str, event_data: dict, cloud_config, depth: int,
                           target: RunTarget, *, hooks: Optional[RunHooks] = None) -> None:
    """The trigger message as a run on ``target``; its answer posted in the thread."""
    from app.services.cloud_agent import (
        _build_conversation_context,
        _event_order_boundary,
        _post_response,
        speaker_label,
    )

    channel_target = event_data.get("target", "")
    agent_name = cloud_config.agent_name
    from app.services.virtual_rooms import is_virtual_target, snapshot
    virtual = is_virtual_target(channel_target)
    payload = event_data.get("payload", {}) or {}
    content = (payload.get("content") or "").strip()
    if not content:
        return

    history = _build_conversation_context(
        db,
        workspace_id,
        channel_target,
        agent_name,
        conversation_source=event_data.get("source"),
        exclude_event_id=event_data.get("id"),
        before_timestamp=_event_order_boundary(event_data),
        max_chars=_CONTEXT_CHARS,
        attribute_speakers=True,
    )
    from app.services.room_roster import safe_room_note
    room = safe_room_note(db, workspace_id, channel_target, agent_name,
                          event_data.get("source"), event_data.get("metadata"))
    if target.room_facts:
        from app.services.room_roster import safe_room_facts
        target.room = safe_room_facts(db, workspace_id, channel_target, agent_name,
                                      event_data.get("source"), event_data.get("metadata"),
                                      direct=target.dm_facts)
    # The team's knowledge base, what of it this bot may read and bears on the
    # message (app/services/bot_knowledge.py): Pixel Bot and Hermes call no
    # tools of ours, so it goes with the work.
    from app.boundary.conversations import knowledge_context_for
    knowledge = knowledge_context_for(db, workspace_id, agent_name, content)
    # How this run may open an issue: a reference for this message alone
    # (app/services/bot_issues.py, routers/bot_tools.py). Erawan Builder files none.
    tools = None
    if agent_name != config.ERAWAN_BUILDER_AGENT and getattr(cloud_config, "id", None):
        from app.services.bot_issues import mcp_note, run_note, run_reference
        use_mcp = target.issue_tool and (await capabilities(target) or {}).get("mcp") is True
        try:
            reference = run_reference(cloud_config, channel_target, event_data.get("source") or "",
                                      event_data.get("id"), depth)
        except RuntimeError:  # no WORKSPACE_SESSION_SECRET to sign with: the run goes without
            reference = None
        if reference and use_mcp:
            from app.routers.bot_mcp import MCP_PATH
            tools = mcp_note()
            target.run_mcp = {"name": "workspace", "url": f"{config.PUBLIC_API_BASE.rstrip('/')}{MCP_PATH}",
                              "headers": {"Authorization": f"Bearer {reference}"}}
        elif reference:
            tools = run_note(reference, tool_only=target.issue_tool)
    # The files attached to the message: this bot has no file tool of ours
    # (app/services/message_attachments.py).
    from app.services.message_attachments import attachments_note, has_files, run_files
    file_event, file_options = event_data, {}
    if virtual:
        assignment, original = EventStore(db, workspace_id, Service()).virtual_source(
            channel_target.removeprefix("channel/"), agent_name,
        )
        if not assignment or assignment.note != event_data.get("id"):
            return
        file_event = snapshot(original)
        file_options = {"reader_address": f"openagents:{agent_name}"}
    sent: dict = {}
    if target.files and has_files(db, workspace_id, file_event, **file_options):
        takes = await files_capability(target)
        if takes:
            sent = run_files(db, workspace_id, file_event, max_bytes=takes["max_bytes"],
                             max_count=takes["max_count"], **file_options)
            target.run_files = list(sent.values()) or None
    files = attachments_note(db, workspace_id, file_event, sent=set(sent), **file_options)
    # What the room's settings ask of this bot here (Pixel Team #35): nearest the message.
    from app.services.thread_collaboration import instructions_for
    room_rules = instructions_for(db, workspace_id, channel_target, agent_name)
    apart = target.context_apart and (await capabilities(target) or {}).get("context") is True
    # When to answer at all (Pixel Team #72). A reaction's trigger says it
    # itself; Erawan Builder answers commands, never chat.
    from app.services.bot_reactions import reaction_of
    from app.services.reply_rule import ANSWER
    rule = None if reaction_of(event_data) or agent_name == config.ERAWAN_BUILDER_AGENT else ANSWER
    # Release the DB connection for the length of the run (see _invoke_chat_agent).
    db.rollback()

    text = _compose_input(history, speaker_label(event_data.get("source") or "", payload), content, anchored=virtual)
    if apart:
        # What the room said goes as the input; what only the bot should read goes apart.
        target.run_context = "\n\n".join(p for p in (rule, tools, knowledge, room, files, room_rules) if p) or None
    else:
        if rule:
            text = rule + "\n\n" + text
        if files:
            text = text + "\n\n" + files
        if room_rules:
            text = room_rules + "\n\n" + text
        if room:
            text = room + "\n\n" + text
        if knowledge:
            text = knowledge + "\n\n" + text
        if tools:
            text = tools + "\n\n" + text
    session_key = f"openagents:{workspace_id}:{channel_target}"
    logger.info("hermes_agent: %s run for %s on %s in %s at %s", target.label, agent_name,
                event_data.get("id"), channel_target, target.root)

    notes: list[str] = []
    # Recorded while it runs, so another server picks it up if this one stops
    # in a deploy (business/hosted_runs.py, Pixel Team #43).
    trigger_id = event_data.get("id")
    target.bot = agent_name
    if hooks is not None:
        target.on_started = hooks.started
    try:
        answer = await _run(target, text, session_key, trigger_id, notes)
    finally:
        if hooks is not None:
            hooks.finished()
    from app.services.reply_rule import is_no_reply
    if notes and not (virtual and is_no_reply(answer)):
        answer = (answer + "\n\n" if answer else "") + "\n".join(notes)
    await deliver_answer(db, workspace_id, event_data, cloud_config, depth, target, answer, [])


async def deliver_answer(db, workspace_id: str, event_data: dict, cloud_config, depth: int,
                         target: "RunTarget", answer: str, notes: list, picked_up: bool = False) -> None:
    """Post a finished run's answer in the thread, as the run's follower would
    (also for a run picked up after a restart: follow_picked_up)."""
    from app.services.cloud_agent import _post_response

    agent_name = cloud_config.agent_name
    channel_target = event_data.get("target", "")
    from app.services.virtual_rooms import is_virtual_target
    if is_virtual_target(channel_target):
        from app.boundary.conversations import conversation_reads

        with conversation_reads(db, workspace_id) as reads:
            if not reads.complete_assistant_read(channel_target.removeprefix("channel/"), agent_name, event_data.get("id")):
                return
    # A run that finished with nothing to say is no reply (reply_rule.py, as
    # NO_REPLY is); one that failed raised before this. Erawan Builder answers
    # a coding agent's line that is not a command with nothing too
    # (Erawan's builder.team_command).
    if not (answer or "").strip():
        logger.info("hermes_agent: %s finished %s with no reply", agent_name, event_data.get("id"))
        return
    from app.services.bot_reactions import reaction_of
    reaction = reaction_of(event_data)
    if (picked_up or target.run_mcp) and answered_already(db, workspace_id, agent_name, event_data):
        # The first follower got to post it before it stopped, or the bot posted
        # its answer itself with workspace_post_reply (routers/bot_mcp.py).
        return

    reply = answer
    # A bot this answer @-mentions in the room is woken, as when a Grok Bot or
    # a ChatGPT dot posts one (bot_post.py). The run's depth carries on, so
    # CLOUD_AGENT_MAX_DEPTH still ends a chain of runs answering each other.
    from app.services.bot_post import called_bots_in
    called = called_bots_in(db, workspace_id, channel_target, agent_name, reply)
    await _post_response(
        db, workspace_id, channel_target, agent_name, reply, depth,
        in_reply_to=(reaction or {}).get("message_id") or event_data.get("id"),
        trigger_source=event_data.get("source"),
        explicit_targets=called or None,
        dispatch_room_mentions=bool(called),
        only_if_unanswered=True,
    )


def answered_already(db, workspace_id: str, agent_name: str, event_data: dict) -> bool:
    """True when the bot already answered this trigger here (a run picked up
    after a restart must not post a second time)."""

    from app.services.bot_reactions import reaction_of
    reply_to = (reaction_of(event_data) or {}).get("message_id") or event_data.get("id")
    if not reply_to:
        return False
    from app.services import virtual_rooms
    target = event_data.get("target", "")
    if virtual_rooms.is_virtual_target(target):
        from app.services.event_store import DirectPair, ReplyTo, Whole
        room = virtual_rooms.find(workspace_id, target.removeprefix("channel/"))
        if room is not None and room.answered:
            return True
        source = event_data.get("source", "")
        return EventStore(db, str(workspace_id), Service()).read_events(
            DirectPair(source, f"openagents:{agent_name}"), Whole(),
            EventMatch(type=POSTED, source=f"openagents:{agent_name}", relation=ReplyTo(reply_to)),
            Projection.EXISTS,
        )
    rows = EventStore(db, str(workspace_id), Service()).read_events(
        ExactTarget(event_data.get("target", "")), Latest(100, Order.NEWEST_BY_TIME),
        EventMatch(type=POSTED, source=f"openagents:{agent_name}"), Projection.METADATA,
    )
    return any((m or {}).get("in_reply_to") == reply_to for m in rows)


async def post_interrupted(db, workspace_id: str, event_data: dict, cloud_config, depth: int,
                           target: "RunTarget") -> None:
    """A run a restart cut off and the bot's side no longer knows: say so, not silence."""
    from app.services.cloud_agent import _post_response
    from app.services.virtual_rooms import is_virtual_target
    channel_target = event_data.get("target", "")
    message = f"({target.label}: งานนี้ถูกตัดระหว่างที่เซิร์ฟเวอร์อัปเดต ลองถามอีกครั้ง)"
    await _post_response(
        db, workspace_id, channel_target, cloud_config.agent_name,
        f"[Error] {message}" if is_virtual_target(channel_target) else message, depth,
        status_kind="error", in_reply_to=event_data.get("id"),
        trigger_source=event_data.get("source"),
    )


async def follow_picked_up(db, cloud_config, target: "RunTarget", record) -> None:
    """A run another server followed until it stopped (business/hosted_runs.py):
    poll it to its end and post its answer once, or say it was cut off."""
    agent_name = record.agent
    trigger = record.trigger
    logger.info("run_ledger: picking up %s's run %s on %s", agent_name, record.run_id, record.trigger_id)
    session_key = f"openagents:{record.workspace}:{trigger.get('target', '')}"
    status, output, _error = await poll_run(target, record.run_id, session_key)
    if status == "completed":
        await deliver_answer(db, record.workspace, trigger, cloud_config, record.depth, target, output or "", [],
                             picked_up=True)
        return
    from app.services.bot_reactions import reaction_of
    from app.services.virtual_rooms import is_virtual_target
    # A note is told regardless; elsewhere a reaction or an answered trigger gets nothing.
    if is_virtual_target(trigger.get("target")) or (
        not reaction_of(trigger) and not answered_already(db, record.workspace, agent_name, trigger)
    ):
        await post_interrupted(db, record.workspace, trigger, cloud_config, record.depth, target)


def target_for(cloud_config) -> Optional["RunTarget"]:
    """Where a run of this bot goes, as invoke_*_agent builds it (to pick one up)."""
    from app.services.changbot_agent import CHANGBOT_PROVIDER, ERAWANOPS_PROVIDER, _ops_target, _pixelbot_target
    if cloud_config.provider == CHANGBOT_PROVIDER:
        return _pixelbot_target(cloud_config.api_key)
    if cloud_config.provider == ERAWANOPS_PROVIDER:
        return _ops_target(cloud_config.api_key)
    if cloud_config.provider == HERMES_PROVIDER:
        base = api_base(cloud_config.base_url)
        return RunTarget(root=f"{base}/v1", api_key=cloud_config.api_key) if base else None
    return None


async def poll_run(target: "RunTarget", run_id: str, session_key: str):
    """Follow a run someone else started, by polling, to its end -> (status, output, error)."""
    headers = _headers(target, session_key)
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as http:
        return await _poll(http, target, headers, run_id, time.monotonic() + _RUN_TIMEOUT)


def _compose_input(history: list[dict], speaker: str, content: str, *, anchored: bool = False) -> str:
    """The trigger, preceded by what others said since the agent's last reply.

    Hermes already holds its own earlier turns in this thread's session, so
    resending them would only spend its context.
    """
    since = history
    if not anchored:
        for i in range(len(history) - 1, -1, -1):
            if history[i].get("role") == "assistant":
                since = history[i + 1:]
                break
    lines = [m.get("content", "") for m in since if m.get("content")]
    message = f"[{speaker}] {content}" if speaker else content
    if not lines:
        return message
    return (
        ("Messages around the original workspace message, oldest first:\n" if anchored else
         "Messages in this workspace thread since your last reply, oldest first:\n")
        + "\n".join(lines)
        + "\n\nThe message addressed to you:\n"
        + message
    )


def _headers(target: RunTarget, session_key: Optional[str] = None) -> dict:
    headers = {"Authorization": f"Bearer {target.api_key}", **target.headers}
    if session_key and not target.session_in_body:
        headers["X-Hermes-Session-Key"] = session_key
    return headers


async def _run(target: RunTarget, text: str, session_key: str,
               idempotency_key: Optional[str], notes: list) -> str:
    """Start a run and follow it to the end; the answer text, or raise."""
    headers = _headers(target, session_key)
    deadline = time.monotonic() + _RUN_TIMEOUT
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=CONNECT_LIMIT)) as http:
        start_headers = dict(headers)
        if idempotency_key:
            # A retried trigger never starts a second run.
            start_headers["Idempotency-Key"] = f"openagents-{idempotency_key}"[:255]
        body = {"input": text}
        if target.session_in_body:
            body["session_key"] = session_key
        if target.room_facts and target.room is not None:
            body["room"] = target.room
        if target.run_files:
            body["files"] = target.run_files
        if target.run_context:
            body["context"] = target.run_context
        if target.run_mcp:
            body["mcp"] = target.run_mcp
        try:
            r = await start_run(http, target.root, start_headers, body, Callee(target.bot, target.label, None), BOT_RULE)
        except httpx.HTTPStatusError as exc:
            if target.own_errors:
                raise AgentRunError(_reason(exc.response)) from exc
            raise RuntimeError(f"{target.label} refused the run (HTTP {exc.response.status_code}): "
                               f"{_reason(exc.response)}") from exc
        except httpx.HTTPError as exc:
            # Some httpx errors have no text of their own.
            raise RuntimeError(f"could not reach {target.label} ({exc.__class__.__name__})") from exc
        run_id = (r.json() or {}).get("run_id")
        if not run_id:
            raise RuntimeError(f"{target.label} did not return a run id")
        if target.on_started is not None:
            await target.on_started(run_id)

        deltas: list[str] = []
        try:
            outcome = await _follow_stream(http, target, headers, run_id, deltas, deadline, notes)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            logger.info("hermes_agent: event stream for %s lost (%s); polling", run_id, exc)
            outcome = None
        if outcome is None:
            outcome = await _poll(http, target, headers, run_id, deadline)

        status, output, error = outcome
        if status == "completed":
            return output if output else "".join(deltas).strip()
        if status == "timeout":
            await _stop(http, target, headers, run_id)
            raise RuntimeError(f"{target.label} did not finish within {int(_RUN_TIMEOUT)} seconds; the run was stopped")
        if target.own_errors and error:
            raise AgentRunError(str(error.get("message") or error) if isinstance(error, dict) else str(error))
        raise RuntimeError(f"{target.label} run {status}" + (f": {error}" if error else ""))


def _reason(r) -> str:
    """The message a refusal carries, for the thread."""
    try:
        body = r.json() or {}
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:200]
        return str(body.get("message") or err or r.text)[:200]
    except ValueError:
        return r.text[:200]


async def _follow_stream(http, target, headers, run_id, deltas, deadline, notes):
    """Read the run's events until a terminal one -> (status, output, error),
    or None when the stream cannot be had.

    A stream that goes quiet is picked up again from the last event seen
    (Last-Event-ID): a long tool call sends nothing, and neither Hermes nor
    the Pixel Bot gateway keeps the line alive meanwhile.
    """
    url = f"{target.root}/runs/{run_id}/events"
    timeout = httpx.Timeout(30.0, read=_STREAM_IDLE)
    last_id: list[Optional[str]] = [None]
    while time.monotonic() < deadline:
        resume = dict(headers)
        if last_id[0] is not None:
            resume["Last-Event-ID"] = last_id[0]
        try:
            async with http.stream("GET", url, headers=resume, timeout=timeout) as resp:
                if resp.status_code != 200:
                    return None
                async for event in _sse_events(resp, last_id):
                    name = event.get("event") or ""
                    if name in ("message.delta", "assistant.delta"):
                        deltas.append(event.get("delta") or "")
                    elif name == "approval.request":
                        await _on_approval(http, target, headers, run_id, event, notes)
                    elif name == "run.completed":
                        return "completed", (event.get("output") or "").strip(), None
                    elif name in ("run.failed", "run.cancelled"):
                        return name.split(".", 1)[1], None, event.get("error") or event.get("turn_exit_reason")
                    elif name == "error":
                        return "failed", None, event.get("message")
                    if time.monotonic() > deadline:
                        return "timeout", None, None
        except httpx.ReadTimeout:
            if last_id[0] is None:
                # Nothing to resume from: let the caller poll instead.
                return None
            logger.info("hermes_agent: %s quiet for %ds; resuming after event %s", run_id, int(_STREAM_IDLE), last_id[0])
            continue
        # Closed without a terminal event: the run's status says the rest.
        return None
    return "timeout", None, None


async def _sse_events(resp, last_id: Optional[list] = None) -> AsyncIterator[dict]:
    """JSON payloads of a server-sent event stream (comment frames skipped);
    each frame's ``id:`` is kept in ``last_id[0]`` for resuming."""
    data: list[str] = []
    frame_id: Optional[str] = None
    async for line in resp.aiter_lines():
        if not line:
            if data:
                try:
                    payload = json.loads("\n".join(data))
                except ValueError:
                    payload = None
                if last_id is not None and frame_id is not None:
                    last_id[0] = frame_id
                if payload is not None:
                    yield payload
                data, frame_id = [], None
            continue
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line.startswith("id:"):
            frame_id = line[3:].strip()


async def _poll(http, target, headers, run_id, deadline):
    """GET the run until it ends -> (status, output, error)."""
    while time.monotonic() < deadline:
        r = await http.get(f"{target.root}/runs/{run_id}", headers=headers)
        if r.status_code == 200:
            body = r.json() or {}
            status = body.get("status")
            if status in _TERMINAL:
                return status, (body.get("output") or "").strip(), body.get("error")
        elif r.status_code == 404:
            return "failed", None, f"{target.label} no longer knows this run"
        await asyncio.sleep(3)
    return "timeout", None, None


async def _on_approval(http, target, headers, run_id, event, notes) -> None:
    """An approval the agent asks for: answered here, or left to its owner."""
    what = event.get("description") or event.get("command") or "an action"
    if target.approvals == "owner":
        # Somebody else holds the answer (Pixel Bot: a card on the owner's
        # phone). Say once what the run waits on; the stream carries on when
        # it is answered.
        note = f"({target.label} asked its owner to approve {what}.)"
        if note not in notes:
            notes.append(note)
        return
    body = {"choice": "deny"}
    request_id = event.get("request_id") or event.get("approval_id")
    if request_id:
        body["request_id"] = request_id
    try:
        await http.post(f"{target.root}/runs/{run_id}/approval", headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning("hermes_agent: could not answer approval on %s: %s", run_id, exc)
    notes.append(f"({target.label} asked for approval — {what} — which this workspace cannot give yet, so it was declined.)")


async def _stop(http, target, headers, run_id) -> None:
    try:
        await http.post(f"{target.root}/runs/{run_id}/stop", headers=headers)
    except httpx.HTTPError:
        pass


_CAPABILITIES: dict = {}
_CAPABILITIES_TTL = 600.0


async def capabilities(target: RunTarget) -> Optional[dict]:
    """The run server's capabilities ({root}/capabilities), or None when it does
    not answer them. Asked once per ten minutes per server and key; a failure
    never stops a run, which then goes as it always did."""
    import hashlib

    key = (target.root, hashlib.sha256(target.api_key.encode()).hexdigest())
    hit = _CAPABILITIES.get(key)
    if hit and time.monotonic() - hit[0] < _CAPABILITIES_TTL:
        return hit[1]
    caps = None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as http:
            r = await http.get(f"{target.root}/capabilities", headers={"Authorization": f"Bearer {target.api_key}"})
        body = r.json() if r.status_code == 200 else None
        caps = body if isinstance(body, dict) else None
    except Exception:
        logger.info("hermes_agent: %s capabilities unreadable", target.label, exc_info=True)
        caps = None
    _CAPABILITIES[key] = (time.monotonic(), caps)
    return caps


async def files_capability(target: RunTarget) -> Optional[dict]:
    """{"max_bytes", "max_count"} when the run server says it takes files with a
    run (its capabilities' "files"), else None."""
    files = (await capabilities(target) or {}).get("files")
    if not isinstance(files, dict):
        return None
    try:
        max_bytes, max_count = int(files.get("max_bytes") or 0), int(files.get("max_count") or 0)
    except (TypeError, ValueError):
        return None
    return {"max_bytes": max_bytes, "max_count": max_count} if max_bytes > 0 and max_count > 0 else None


async def probe_root(root: str, api_key: str, label: str = "Hermes", credential: str = "key") -> Optional[str]:
    """None when a runs server answers {root}/capabilities with this credential, else why not."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http:
            r = await http.get(f"{root}/capabilities", headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        return f"no {label} answered at {root} ({exc.__class__.__name__})"
    if r.status_code in (401, 403):
        return f"{label} refused the {credential}"
    if r.status_code != 200:
        return f"{root}/capabilities answered HTTP {r.status_code}"
    return None


async def probe(base_url: str, api_key: str) -> Optional[str]:
    """None when a Hermes API server answers at base_url with this key, else why not."""
    return await probe_root(f"{api_base(base_url)}/v1", api_key)
