# -*- coding: utf-8 -*-
"""
Cloud agent invocation — background task that calls third-party APIs
when a message is routed to a cloud agent.

Wired into routers/events.py via FastAPI BackgroundTasks, same pattern
as push.py.
"""

import asyncio
import json as _json
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select

from app.config import config
from app.business.conversations import AppendedMessage
from app.business.watches import WatchFollowUp, WatchItem
from app.database import SessionLocal
from app.models import CloudAgentConfig, FileRecord, Workspace, WorkspaceMember
from app.services.cloud_providers import (
    audio_generation,
    chat_completion,
    chat_completion_tools,
    image_generation,
)
from app.services.event_store import BeforeTime, Channel as EventChannel, DirectPair, EventMatch, EventStore, Latest, Service

logger = logging.getLogger(__name__)

# Keep blocking ORM work (including channel lock waits) off the HTTP loop.
# Bound concurrent invocations and queue excess work before opening a session.
_cloud_executor = ThreadPoolExecutor(
    max_workers=int(os.environ.get("CLOUD_AGENT_WORKERS", "2")),
    thread_name_prefix="cloud-agent",
)
# Follow-up hooks can invoke another cloud agent. They must outlive the current
# invocation loop, whose default executor asyncio.run() joins on shutdown.
_followup_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cloud-followup")
_in_cloud_worker = ContextVar("in_cloud_worker", default=False)


@dataclass(frozen=True)
class HostedPost:
    posted: AppendedMessage
    watches: WatchFollowUp


def bind_direct_reply(post):
    global _post_direct_reply
    _post_direct_reply = post


def bind_assistant_reply(post):
    global _post_assistant_reply
    _post_assistant_reply = post


def bind_room_reply(post, route_completion, classify_task):
    global _post_room_reply, _route_room_completion, _classify_task_post
    _post_room_reply = post
    _route_room_completion = route_completion
    _classify_task_post = classify_task


def bind_post_audience(tell):
    global _tell_about_posted
    _tell_about_posted = tell

# The image prompt composer only needs enough history to resolve references
# like "the brief above" and runs on a small router model, so it gets a much
# tighter context budget than the chat path.
_IMAGE_CONTEXT_MAX_CHARS = 8000

# Why a tool-loop answer came back empty, when the model did not simply stop
# with nothing to say: the room is told, not left in silence (Pixel Team #72).
_EMPTY_BECAUSE = {
    "length": "the answer ran out of tokens before it said anything",
    "content_filter": "the provider's content filter removed the answer",
}


def _with_reply_rule(system_prompt: Optional[str], event_data: dict) -> str:
    """The owner's system prompt with when to reply (reply_rule.py) after it.
    A reaction's trigger carries its own rule (bot_reactions.py)."""
    from app.services.bot_reactions import reaction_of
    from app.services.reply_rule import ANSWER
    if reaction_of(event_data):
        return system_prompt or ""
    return f"{system_prompt}\n\n{ANSWER}" if system_prompt else ANSWER


def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "****"
    return key[:4] + "..." + key[-4:]


def _reply_route(target: str, trigger_source: Optional[str]) -> Optional[tuple[str, str]]:
    """Return the reply target and visibility for a triggering event.

    A channel reply stays in the channel. An address-targeted event is a DM,
    so the response must go back to the triggering source and remain direct.
    Without a source there is no safe DM recipient.
    """
    if target.startswith("channel/"):
        return target, "channel"
    if trigger_source:
        return trigger_source, "direct"
    return None


def speaker_label(source: str, payload: Optional[dict] = None) -> str:
    """Short author label for speaker-attributed context.

    Agents by agent name; humans by their profile name (stamped on the
    payload server-side), else the client-sent name, else the email local
    part. Flattened to one short token run so a name
    can never inject extra transcript lines or fake labels.
    """
    import re as _re

    payload = payload or {}
    source = source or ""
    if source.startswith("openagents:"):
        name = source[len("openagents:") :]
    elif source.startswith("system:"):
        # Timer fires, routine kicks, watch wake-ups: label as the system
        # source so the assistant never mistakes them for a human speaking.
        name = source
    else:
        name = (payload.get("sender_display_name") or "").strip()
        if not name:
            # Older messages carry no server-stamped name; the client's
            # sender_name is usable unless it is just the email again.
            name = (payload.get("sender_name") or "").strip()
            if "@" in name or name.lower() in ("user", "unknown"):
                name = ""
        if not name:
            email = (payload.get("sender_email") or "").strip()
            name = email.split("@", 1)[0] if email else ""
    name = _re.sub(r"[\s\[\]]+", " ", name).strip()
    return name[:40] or "user"


def _coordinated_handoff(metadata):
    # The posting entry strips any client-supplied copy of this metadata.
    handoff = metadata.get('orchestration') or {}
    if not isinstance(handoff, dict):
        return False
    step = handoff.get('step')
    return (config.COMPLETION_ROUTING_ENABLED and handoff.get('action') == 'next'
            and bool(handoff.get('root_id')) and type(step) is int
            and 1 <= step <= config.COMPLETION_ROUTING_MAX_HANDOFFS)


async def invoke_cloud_agents(workspace_id: str, event_data: dict) -> None:
    """Background task: invoke any cloud agents targeted by a message event."""
    if _in_cloud_worker.get():
        # A coordinated handoff stays on its current worker. Re-queueing it
        # could deadlock when all workers are awaiting their next handoff.
        await _invoke_cloud_agents(workspace_id, event_data)
        return
    await asyncio.get_running_loop().run_in_executor(
        _cloud_executor, copy_context().run, _run_cloud_invocation, workspace_id, event_data,
    )


def _run_cloud_invocation(workspace_id: str, event_data: dict) -> None:
    token = _in_cloud_worker.set(True)
    try:
        # Session creation, use, and closure all belong to this worker thread.
        asyncio.run(_invoke_cloud_agents(workspace_id, event_data))
    finally:
        _in_cloud_worker.reset(token)


async def _invoke_cloud_agents(workspace_id: str, event_data: dict) -> None:
    metadata = event_data.get("metadata") or {}
    target_agents = metadata.get("target_agents") or []

    if not target_agents or target_agents == ["__no_response__"]:
        return

    depth = metadata.get("cloud_agent_depth", 0)
    if depth >= config.CLOUD_AGENT_MAX_DEPTH and not _coordinated_handoff(metadata):
        logger.warning("cloud_agent: max depth %d reached, skipping", depth)
        return

    agents = dict.fromkeys(name for name in target_agents if name != "__no_response__")
    await asyncio.gather(*(_invoke_target(workspace_id, event_data, name, depth) for name in agents))


async def _invoke_target(workspace_id: str, event_data: dict, agent_name: str, depth: int) -> None:
    # Each target owns its transaction while other targets may be running.
    db = SessionLocal()
    try:
        cloud_config = db.execute(
            select(CloudAgentConfig).where(
                CloudAgentConfig.workspace_id == workspace_id,
                CloudAgentConfig.agent_name == agent_name,
                CloudAgentConfig.status == "active",
            )
        ).scalar_one_or_none()
        if not cloud_config:
            return

        try:
            from app.services.bot_presence import running
            async with running(workspace_id, agent_name, event_data.get("target", "")):
                await _invoke_single(db, workspace_id, event_data, cloud_config, depth)
        except asyncio.CancelledError:
            from app.services.virtual_rooms import is_virtual_target
            if is_virtual_target(event_data.get("target")) and cloud_config.provider in ("hermes", "changbot"):
                db.rollback()
                await _post_error_message(workspace_id, event_data, agent_name, "The run was cancelled")
            raise
        except Exception as exc:
            logger.exception("cloud_agent: failed to invoke %s (%s/%s)",
                             agent_name, cloud_config.provider, cloud_config.model)
            from app.services.bot_reactions import reaction_of
            if reaction_of(event_data):
                return  # A reaction is feedback that a bot may leave unanswered.
            from app.services.hermes_agent import AgentRunError
            if isinstance(exc, AgentRunError):
                message = str(exc)[:500]
            else:
                error_detail = str(exc)[:200] if str(exc) else "Unknown error"
                message = f"Failed to get a response from {cloud_config.provider}/{cloud_config.model}: {error_detail}"
            # Error posting owns a fresh session after a failed invocation.
            db.rollback()
            await _post_error_message(workspace_id, event_data, agent_name, message)
    finally:
        db.close()


async def _invoke_single(
    db,
    workspace_id: str,
    event_data: dict,
    cloud_config: CloudAgentConfig,
    depth: int,
) -> None:
    """Invoke a single cloud agent and post the response."""
    from app.services.yumi import YUMI_PROVIDER
    from app.services.personal_assistant import may_invoke
    from app.services.hermes_agent import HERMES_PROVIDER, invoke_hermes_agent
    from app.services.changbot_agent import (
        CHANGBOT_PROVIDER, ERAWANOPS_PROVIDER, invoke_changbot_agent, invoke_erawanops_agent,
    )
    from app.services.grokbot_agent import GROKBOT_PROVIDER, invoke_grokbot_agent
    from app.services.dots_agent import DOTS_PROVIDER, invoke_dots_agent
    if cloud_config.provider == YUMI_PROVIDER and not may_invoke(db, workspace_id, event_data):
        logger.info("Yumi: ignoring invocation outside a personal conversation")
        return
    if cloud_config.provider == HERMES_PROVIDER:
        await invoke_hermes_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.provider == CHANGBOT_PROVIDER:
        await invoke_changbot_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.provider == ERAWANOPS_PROVIDER:
        await invoke_erawanops_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.provider == GROKBOT_PROVIDER:
        await invoke_grokbot_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.provider == DOTS_PROVIDER:
        await invoke_dots_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.provider == YUMI_PROVIDER or cloud_config.category == "assistant":
        await _invoke_assistant_agent(db, workspace_id, event_data, cloud_config, depth)
    elif cloud_config.category == "image":
        await _invoke_image_agent(db, workspace_id, event_data, cloud_config)
    elif cloud_config.category == "audio":
        await _invoke_audio_agent(db, workspace_id, event_data, cloud_config)
    else:
        await _invoke_chat_agent(db, workspace_id, event_data, cloud_config, depth)


async def _invoke_chat_agent(
    db,
    workspace_id: str,
    event_data: dict,
    cloud_config: CloudAgentConfig,
    depth: int,
) -> None:
    """Invoke a chat cloud agent."""
    channel_target = event_data.get("target", "")
    agent_name = cloud_config.agent_name

    # Capture config into locals up front so we don't touch the (soon-expired)
    # ORM object after releasing the DB connection below (see db.rollback()
    # before the LLM call).
    provider = cloud_config.provider
    model = cloud_config.model
    api_key = cloud_config.api_key
    base_url = cloud_config.base_url
    system_prompt = cloud_config.system_prompt
    thread_instructions = (event_data.get("metadata", {}).get("thread_agent_instructions") or {}).get(agent_name)
    if isinstance(thread_instructions, str) and thread_instructions.strip():
        system_prompt = (system_prompt or "") + "\n\nCollaboration instructions for this thread only:\n" + thread_instructions[:10000]
    system_prompt = _with_reply_rule(system_prompt, event_data)
    max_tokens = cloud_config.max_tokens

    # The char budget covers the whole request, not just history — system
    # prompt and the trigger message spend from it first, history gets the
    # remainder. An absurdly long trigger is truncated so the assembled
    # payload always stays within CLOUD_AGENT_MAX_CONTEXT_CHARS.
    content = event_data.get("payload", {}).get("content", "")
    total_budget = config.CLOUD_AGENT_MAX_CONTEXT_CHARS
    system_len = len(system_prompt or "")
    if system_len >= total_budget:
        # Without this the trigger would be truncated to an empty string and
        # the invocation silently dropped. Raising surfaces the problem to
        # the user via the caller's error handler instead.
        raise ValueError(
            f"system prompt ({system_len} chars) leaves no room in the "
            f"context budget ({total_budget} chars) — shorten the prompt or "
            f"raise CLOUD_AGENT_MAX_CONTEXT_CHARS"
        )
    if content and system_len + len(content) > total_budget:
        logger.warning(
            "cloud_agent: trigger message for %s exceeds the context budget " "(%d + %d > %d chars), truncating",
            agent_name,
            system_len,
            len(content),
            total_budget,
        )
        content = content[: max(0, total_budget - system_len)]

    messages = _build_conversation_context(
        db,
        workspace_id,
        channel_target,
        agent_name,
        conversation_source=event_data.get("source"),
        exclude_event_id=_context_event_id(event_data),
        before_timestamp=_event_order_boundary(event_data),
        max_chars=max(0, total_budget - system_len - len(content)),
    )

    if content:
        # The files attached to the trigger, which this path cannot fetch itself
        # (app/services/message_attachments.py).
        from app.services.message_attachments import attachments_note
        files = attachments_note(db, workspace_id, event_data)
        messages.append({"role": "user", "content": content + ("\n\n" + files if files else "")})

    if not messages:
        return

    logger.info(
        "cloud_agent: invoking %s (%s/%s) with %d messages",
        agent_name,
        provider,
        model,
        len(messages),
    )

    # Release the DB connection while we wait on the (multi-second) LLM call.
    # Holding it idle-in-transaction across the wait gets it dropped by
    # Postgres/pgbouncer -> "SSL connection has been closed unexpectedly" on
    # the next query. pool_pre_ping re-validates on the next checkout.
    db.rollback()

    response_text = await chat_completion(
        api_key=api_key,
        provider=provider,
        model=model,
        messages=messages,
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        base_url=base_url,
    )

    await _post_response(
        db, workspace_id, channel_target, agent_name,
        response_text, depth, in_reply_to=event_data.get("id"),
        trigger_source=event_data.get("source"),
    )


async def _invoke_assistant_agent(
    db,
    workspace_id: str,
    event_data: dict,
    cloud_config: CloudAgentConfig,
    depth: int,
) -> None:
    """Invoke a tool-using assistant agent (Yumi) with a hand-rolled
    function-calling loop.

    Unlike the single-shot chat path, this lets the agent call server-side
    tools (list/create threads, etc.) across several turns before producing a
    final answer, which is posted as a normal chat message.
    """
    from app.services import yumi
    from app.services.personal_assistant import may_invoke
    if cloud_config.provider == yumi.YUMI_PROVIDER and not may_invoke(db, workspace_id, event_data):
        return

    channel_target = event_data.get("target", "")
    agent_name = cloud_config.agent_name

    # Capture config into locals: we release the DB connection between LLM
    # calls (below), which expires ORM objects, so we must not read from
    # cloud_config inside the loop.
    provider = cloud_config.provider
    model = yumi.resolve_model(cloud_config)
    max_tokens = cloud_config.max_tokens or config.YUMI_MAX_TOKENS
    api_key, base_url = yumi.resolve_credentials(cloud_config)
    if not api_key:
        logger.error("assistant %s: no API key configured", agent_name)
        await _post_error_message(
            workspace_id,
            event_data,
            agent_name,
            "This assistant isn't configured on the server yet (missing key).",
        )
        return

    # Speaker-attributed transcript: the assistant coordinates a group chat,
    # so it must know whether a line came from the human or from another
    # agent (and which one). The trigger message is labelled the same way.
    trigger_source = event_data.get("source") or ""
    trigger_payload = event_data.get("payload") or {}
    trigger_is_human = trigger_source.startswith("human:")
    messages = _build_conversation_context(
        db,
        workspace_id,
        channel_target,
        agent_name,
        conversation_source=event_data.get("source"),
        exclude_event_id=_context_event_id(event_data),
        before_timestamp=_event_order_boundary(event_data),
        attribute_speakers=True,
    )
    content = trigger_payload.get("content", "")
    if content:
        label = speaker_label(trigger_source, trigger_payload)
        messages.append({"role": "user", "content": f"[{label}] {content}"})
    if not messages:
        return

    channel_name = channel_target[len("channel/") :] if channel_target.startswith("channel/") else None

    # Yumi's tools go through the real workspace HTTP API (in-process ASGI) —
    # never direct DB access — as the person it is working for, so it can see
    # and do only what that person can. Nobody verified to act for → no tools.
    workspace = db.execute(select(Workspace).where(Workspace.id == workspace_id)).scalar_one_or_none()
    if not workspace:
        logger.error("assistant %s: workspace %s not found", agent_name, workspace_id)
        return
    from app.services.personal_assistant import acting_email
    acting_for = acting_email(db, workspace_id, event_data)
    if not acting_for:
        logger.info("assistant %s: no verified person to act for (%s) — staying silent",
                    agent_name, trigger_source or "unknown source")
        return
    api = yumi.WorkspaceApi(workspace_id, acting_for)

    # The built-in only speaks in threads a human added it to. Routing already
    # never targets it elsewhere; this keeps the rule true even if some future
    # path targets it directly.
    if channel_name and not await yumi.is_thread_participant(api, channel_name, agent_name):
        logger.info(
            "assistant %s: not a participant of %s — staying silent",
            agent_name,
            channel_name,
        )
        return

    system_prompt = cloud_config.system_prompt or yumi.YUMI_SYSTEM_PROMPT
    system_prompt = system_prompt + "\n\n" + await yumi.workspace_state_summary(api)
    # Answer in terms of the app the user is actually holding.
    platform_guide = yumi.client_platform_guide(event_data.get("metadata"))
    if platform_guide:
        system_prompt += "\n\n" + platform_guide
    thread_instructions = (event_data.get("metadata", {}).get("thread_agent_instructions") or {}).get(agent_name)
    if isinstance(thread_instructions, str) and thread_instructions.strip():
        system_prompt += "\n\nCollaboration instructions for this thread only:\n" + thread_instructions[:10000]
    thread_block = await yumi.thread_context(api, channel_name, trigger_source, trigger_payload)
    if thread_block:
        system_prompt = system_prompt + "\n\n" + thread_block
    system_prompt = _with_reply_rule(system_prompt, event_data)
    tools = yumi.build_tools()
    max_iters = max(1, config.YUMI_MAX_TOOL_ITERATIONS)

    logger.info(
        "assistant: invoking %s (%s/%s), %d ctx msgs, max %d tool iters",
        agent_name,
        provider,
        model,
        len(messages),
        max_iters,
    )

    final_text = ""
    finish = None
    for i in range(max_iters):
        # On the last allowed iteration, drop tools so the model must answer.
        use_tools = tools if i < max_iters - 1 else None
        # Release the DB connection while we wait on the (multi-second) LLM
        # call. Holding it idle-in-transaction across the wait — especially
        # across several tool-loop iterations — gets it dropped by
        # Postgres/pgbouncer, surfacing as "SSL connection has been closed
        # unexpectedly" on the next query (e.g. in _post_response). The next
        # DB op re-checks-out a validated connection (pool_pre_ping).
        db.rollback()
        msg = await chat_completion_tools(
            api_key=api_key,
            provider=provider,
            model=model,
            messages=messages,
            tools=use_tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            base_url=base_url,
        )
        finish = msg.pop("finish_reason", None)

        tool_calls = msg.get("tool_calls")
        if not tool_calls:
            final_text = msg.get("content", "") or ""
            break

        # Record the assistant's tool-call turn, then execute each call and
        # feed results back as `tool` messages.
        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get("function", {})
            try:
                args = _json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            result = await yumi.execute_tool(
                api,
                agent_name,
                fn.get("name", ""),
                args,
                channel_name=channel_name,
                allow_delegation=trigger_is_human,
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id"),
                    "content": _json.dumps(result, default=str),
                }
            )
    else:
        # The last round, offered no tools, still asked for some.
        raise RuntimeError(f"still calling tools after {max_iters} rounds, with no answer")

    if not final_text.strip():
        if finish == "stop":
            # Nothing to say (reply_rule.py): the same as NO_REPLY.
            logger.info("assistant %s left %s unanswered", agent_name, event_data.get("id"))
            return
        raise RuntimeError(_EMPTY_BECAUSE.get(finish, f"an empty answer (finish_reason {finish})"))

    # Deterministic addressing: the reply is delivered to exactly the agents
    # it @mentions (and to nobody when it mentions none), bypassing the LLM
    # router — which otherwise sometimes woke an agent that was merely
    # referred to, or dropped a real hand-off as "stop". Delegation is
    # human-initiated only: a reply to another agent's message never
    # re-delegates, which is what keeps agent<->agent loops impossible.
    explicit_targets: list = []
    if trigger_is_human:
        members = await yumi.workspace_member_names(api)
        explicit_targets = yumi.delegation_targets(final_text, members, agent_name)

    await _post_response(
        db, workspace_id, channel_target, agent_name, final_text, depth,
        explicit_targets=explicit_targets, in_reply_to=event_data.get("id"),
        trigger_source=event_data.get("source"),
    )


async def _invoke_image_agent(
    db,
    workspace_id: str,
    event_data: dict,
    cloud_config: CloudAgentConfig,
) -> None:
    """Invoke an image generation cloud agent."""
    import re

    channel_target = event_data.get("target", "")
    agent_name = cloud_config.agent_name
    instruction = event_data.get("payload", {}).get("content", "")
    instruction = re.sub(r"@\S+\s*", "", instruction).strip()

    if not instruction:
        return

    # Resolve referential instructions ("based on the content above") into a
    # concrete prompt using recent channel history. Falls back to the raw
    # instruction when no router LLM / no context is available.
    prompt = await _compose_image_prompt(
        db,
        workspace_id,
        channel_target,
        agent_name,
        instruction,
        exclude_event_id=_context_event_id(event_data),
        before_timestamp=_event_order_boundary(event_data),
        conversation_source=event_data.get("source"),
    )
    if not prompt:
        return

    logger.info(
        "cloud_agent: generating image with %s (%s/%s)",
        agent_name,
        cloud_config.provider,
        cloud_config.model,
    )

    image_bytes, image_format = await image_generation(
        api_key=cloud_config.api_key,
        provider=cloud_config.provider,
        model=cloud_config.model,
        prompt=prompt,
        base_url=cloud_config.base_url,
    )

    file_id = await _upload_image(
        db,
        workspace_id,
        channel_target,
        agent_name,
        image_bytes,
        image_format,
        prompt,
    )

    content_type = f"image/{image_format}"
    filename = f"generated_{file_id[:8]}.{image_format}"

    await _post_response(
        db,
        workspace_id,
        channel_target,
        agent_name,
        f"Here's the generated image for: *{instruction[:100]}*",
        depth=0, in_reply_to=event_data.get("id"),
        attachments=[{
            "file_id": file_id,
            "filename": filename,
            "content_type": content_type,
            "size": len(image_bytes),
        }],
        trigger_source=event_data.get("source"),
    )


async def _invoke_audio_agent(
    db,
    workspace_id: str,
    event_data: dict,
    cloud_config: CloudAgentConfig,
) -> None:
    """Invoke a text-to-speech cloud agent."""
    channel_target = event_data.get("target", "")
    agent_name = cloud_config.agent_name
    text = event_data.get("payload", {}).get("content", "")

    if not text:
        return

    logger.info(
        "cloud_agent: generating audio with %s (%s/%s)",
        agent_name,
        cloud_config.provider,
        cloud_config.model,
    )

    audio_bytes, audio_format = await audio_generation(
        api_key=cloud_config.api_key,
        provider=cloud_config.provider,
        model=cloud_config.model,
        text=text,
    )

    file_id = await _upload_image(
        db,
        workspace_id,
        channel_target,
        agent_name,
        audio_bytes,
        audio_format,
        text,
    )

    filename = f"speech_{file_id[:8]}.{audio_format}"

    await _post_response(
        db,
        workspace_id,
        channel_target,
        agent_name,
        f"Generated speech for: *{text[:100]}*",
        depth=0, in_reply_to=event_data.get("id"),
        attachments=[{
            "file_id": file_id,
            "filename": filename,
            "content_type": f"audio/{audio_format}",
            "size": len(audio_bytes),
        }],
        trigger_source=event_data.get("source"),
    )


def _context_event_id(event_data: dict) -> Optional[str]:
    metadata = event_data.get("metadata") or {}
    if (metadata.get("orchestration") or {}).get("action") == "next":
        # The hidden wake repeats the visible reply, which is the model's
        # current input and must be excluded from its conversation history.
        assignment = metadata.get("routing_assignment") or {}
        return assignment.get("message_id") or event_data.get("id")
    return event_data.get("id")


def _event_order_boundary(event_data: dict) -> Optional[int]:
    """Best-effort extraction of the triggering event's timestamp (unix ms)."""
    try:
        return int(event_data.get("timestamp"))
    except (TypeError, ValueError):
        return None


def _build_conversation_context(
    db,
    workspace_id: str,
    channel_target: str,
    agent_name: str,
    exclude_event_id: Optional[str] = None,
    before_timestamp: Optional[int] = None,
    max_chars: Optional[int] = None,
    attribute_speakers: bool = False,
    conversation_source: Optional[str] = None,
) -> list[dict]:
    """Fetch recent messages from the channel as conversation context.

    With attribute_speakers, every non-self message is prefixed with its
    author as ``[name] ``. In a multi-agent thread the plain role mapping
    flattens the human and every other agent into indistinguishable "user"
    turns, so a coordinating agent can't tell who said what; the label
    restores that (the router uses the same ``[label] text`` shape).

    Only events causally prior to the trigger are eligible. When
    before_timestamp is given, rows at or after it are excluded in SQL, so
    a message committed after the trigger can never leak into this request
    and get answered early. Events carry no ordering finer than the unix-ms
    timestamp, so rows sharing the trigger's millisecond are conservatively
    dropped too. Without a boundary, the newest row is assumed to be the
    trigger and skipped (legacy behavior); exclude_event_id is a further
    guard for the id-only case.

    Chat messages are collected newest-first in pages until the window
    holds max_messages of them, the character budget is spent, or the scan
    cap is reached — non-chat rows (status/thinking/todos/anything else)
    never consume window slots. The character budget bounds prompt size for
    models with small context windows, which a message count alone does not.

    The scan cap makes this best-effort, deliberately: without it a busy
    channel would degrade into an unbounded table scan. If the most recent
    max_scanned rows are all noise, older chat history is invisible for
    this turn — a warning is logged when that happens.
    """
    max_messages = config.CLOUD_AGENT_MAX_CONTEXT_MESSAGES
    if max_chars is None:
        max_chars = config.CLOUD_AGENT_MAX_CONTEXT_CHARS

    batch_size = max(max_messages * 3, 100)
    max_scanned = batch_size * 10

    collected: list[dict] = []  # newest -> oldest
    used_chars = 0
    offset = 0
    drop_newest = exclude_event_id is None and before_timestamp is None
    from app.services.virtual_rooms import describe_attachments, is_virtual_target
    virtual = is_virtual_target(channel_target)
    if virtual:
        from app.services.access_model import Principal
        from app.services.event_store import Agent, VirtualRoom

        history = EventStore(db, workspace_id, Agent(Principal("agent", agent_name=agent_name))).read_virtual_history(
            VirtualRoom(channel_target.removeprefix("channel/")),
        )
        if history is None:
            from fastapi import HTTPException
            raise HTTPException(410, "Room no longer exists")
        virtual_history, _ = history
        virtual_history.reverse()
        max_messages = max(max_messages, len(virtual_history))
        drop_newest = False

    while len(collected) < max_messages and offset < max_scanned:
        if channel_target.startswith("channel/"):
            scope = EventChannel(channel_target[8:])
        else:
            # A missing counterpart must fail closed; target alone mixes private DMs.
            if not conversation_source or conversation_source == channel_target:
                return []
            scope = DirectPair(conversation_source, channel_target)
        window = (BeforeTime(before_timestamp, batch_size, offset) if before_timestamp is not None
                  else Latest(batch_size, offset=offset))
        rows = (virtual_history[offset:offset + batch_size] if virtual else
                EventStore(db, workspace_id, Service()).read_messages(
                    scope, window, EventMatch(exclude_completion_assignments=channel_target.startswith("channel/")),
                ))
        if not rows:
            break

        done = False
        for row in rows:
            if drop_newest:
                drop_newest = False
                continue
            if exclude_event_id is not None and row.id == exclude_event_id:
                continue

            payload = row.payload or {}
            if payload.get("message_type", "chat") != "chat":
                continue
            content = payload.get("content", "")
            if virtual:
                content = (content or "") + describe_attachments(payload)
            if not content:
                continue

            source = row.source or ""
            if source == f"openagents:{agent_name}":
                role = "assistant"
            elif source.startswith("human:") or source.startswith("openagents:"):
                role = "user"
            else:
                continue
            if attribute_speakers and role == "user":
                content = f"[{speaker_label(source, payload)}] {content}"

            if used_chars + len(content) > max_chars:
                # Keep at least a truncated newest message so the model
                # is never invoked with the trigger's context fully empty.
                if not collected and max_chars > 0:
                    collected.append({"role": role, "content": content[:max_chars]})
                done = True
                break

            collected.append({"role": role, "content": content})
            used_chars += len(content)
            if len(collected) >= max_messages:
                done = True
                break

        if done or len(rows) < batch_size:
            break
        offset += batch_size

    if len(collected) < max_messages and offset >= max_scanned:
        logger.warning(
            "cloud_agent: context scan cap (%d rows) reached for %s in %s "
            "with only %d chat message(s) collected — older history, if any, "
            "is invisible this turn",
            max_scanned,
            agent_name,
            channel_target,
            len(collected),
        )

    collected.reverse()
    return collected


async def _compose_image_prompt(
    db,
    workspace_id: str,
    channel_target: str,
    agent_name: str,
    instruction: str,
    exclude_event_id: Optional[str] = None,
    before_timestamp: Optional[int] = None,
    conversation_source: Optional[str] = None,
) -> str:
    """Turn a (possibly referential) instruction like "make an image of
    cherie's brief above" into a concrete, self-contained image prompt by
    reading recent channel history.

    Image agents used to render the literal instruction text — so a request
    like "generate an image based on the content above" produced a picture
    of that sentence, because the image path never read context (unlike the
    chat path). Here we feed recent messages + the instruction to a small
    LLM and ask for the final image prompt, mirroring _invoke_chat_agent.

    Falls back to the raw instruction when no router LLM is configured, when
    there is no prior context to resolve against, or on any error — prompt
    composition must never block image generation.
    """
    api_key = config.ROUTER_LLM_API_KEY or config.ANTHROPIC_API_KEY
    if not (config.ROUTER_LLM_ENABLED and api_key):
        return instruction

    system_prompt = (
        "You write prompts for an image-generation model. Read the recent "
        "conversation, then turn the user's latest image request into ONE "
        "concrete, self-contained image prompt.\n"
        "- Resolve references such as 'the content above', \"cherie's brief\", "
        "or 'mkt-bot's summary' to the ACTUAL text from the conversation.\n"
        "- Include the real content/text that should appear in the image.\n"
        "- Preserve any explicit layout, style, format, or aspect-ratio "
        "instructions from the request.\n"
        "- Output ONLY the final image prompt — no preamble, no explanation, "
        "no surrounding quotes."
    )

    user_prompt = f"Image request: {instruction}\n\nWrite the final image prompt."

    # As in the chat path, the budget covers the whole composer request —
    # the system prompt and the full user message (wrapper text included)
    # spend from it first and history gets what remains.
    context = _build_conversation_context(
        db,
        workspace_id,
        channel_target,
        agent_name,
        conversation_source=conversation_source,
        exclude_event_id=exclude_event_id,
        before_timestamp=before_timestamp,
        max_chars=max(0, _IMAGE_CONTEXT_MAX_CHARS - len(system_prompt) - len(user_prompt)),
    )
    if not context:
        return instruction

    provider = config.ROUTER_LLM_PROVIDER
    model = config.ROUTER_LLM_MODEL or ("gpt-4o-mini" if provider == "openai" else "claude-haiku-4-5-20251001")
    messages = list(context)
    messages.append({"role": "user", "content": user_prompt})

    try:
        composed = await chat_completion(
            api_key=api_key,
            provider=provider,
            model=model,
            messages=messages,
            system_prompt=system_prompt,
            max_tokens=1200,
            base_url=config.ROUTER_LLM_BASE_URL or None,
        )
        composed = (composed or "").strip()
        if composed:
            logger.info(
                "cloud_agent: composed image prompt from %d context msg(s) " "(%d -> %d chars)",
                len(context),
                len(instruction),
                len(composed),
            )
            return composed
        return instruction
    except Exception as exc:
        logger.warning(
            "cloud_agent: image prompt composition failed, using raw instruction: %s",
            exc,
        )
        return instruction


async def _upload_image(
    db,
    workspace_id: str,
    channel_target: str,
    agent_name: str,
    image_bytes: bytes,
    image_format: str,
    prompt: str,
) -> str:
    """Upload generated image to file storage."""
    from app.storage import get_file_store

    file_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    from app.services.personal_files import default_file_folder
    from app.services.access_model import Principal
    member = db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name == agent_name,
    )).scalar_one_or_none()
    viewer = Principal("agent", agent_name=agent_name, owner_email=member.owner_email if member else None, workspace_id=workspace_id)
    folder = default_file_folder(db, workspace_id, viewer, channel_target.removeprefix("channel/")) or "uploaded_files"
    filename = f"{folder}/{timestamp}_generated.{image_format}"
    storage_name = f"{timestamp}_generated.{image_format}"

    store = get_file_store()
    loop = asyncio.get_event_loop()
    storage_key = await loop.run_in_executor(
        None,
        store.save,
        workspace_id,
        file_id,
        storage_name,
        image_bytes,
    )

    channel_name = channel_target.replace("channel/", "") if channel_target.startswith("channel/") else None

    record = FileRecord(
        id=file_id,
        workspace_id=workspace_id,
        filename=filename,
        content_type=f"image/{image_format}",
        size=len(image_bytes),
        storage_key=storage_key,
        uploaded_by=f"openagents:{agent_name}",
        channel_name=channel_name,
        owner=f"openagents:{agent_name}",
        visibility=None if channel_name else "public",
    )
    db.add(record)
    db.flush()

    return file_id


async def _post_response(
    db,
    workspace_id: str,
    channel_target: str,
    agent_name: str,
    content: str,
    depth: int,
    attachments: Optional[list] = None,
    explicit_targets: Optional[list] = None,
    status_kind: str = "completed",
    in_reply_to: Optional[str] = None,
    trigger_source: Optional[str] = None,
    extra_metadata: Optional[dict] = None,
    dispatch_room_mentions: bool = False,
    *,
    only_if_unanswered: bool = False,
) -> None:
    """Post the cloud agent's response back to the conversation.

    ``explicit_targets`` (a list, possibly empty) declares exactly which
    agents the message addresses; the routing mod honors it instead of
    asking the LLM router. None means "let the router decide" (legacy).
    ``status_kind`` lets phone preferences distinguish a final reply from
    an agent error.
    """
    from app.models import Workspace
    from openagents.core.onm_events import Event
    from openagents.core.onm_mods import EventRejected
    from app.event_context import EventContext

    from app.services.reply_rule import is_no_reply
    from app.services.virtual_rooms import is_virtual_target
    virtual = is_virtual_target(channel_target)
    if not virtual and is_no_reply(content):
        # The bot chose not to answer (reply_rule.py).
        logger.info("cloud_agent: %s left %s unanswered", agent_name, in_reply_to or channel_target)
        return

    workspace = db.execute(select(Workspace).where(Workspace.id == workspace_id)).scalar_one_or_none()

    if not workspace:
        logger.error("cloud_agent: workspace %s not found", workspace_id)
        return

    if virtual:
        payload = {"content": content, "message_type": "chat"}
        if attachments:
            payload["attachments"] = attachments
        event = Event(type="workspace.message.posted", source=f"openagents:{agent_name}", target=channel_target,
                      payload=payload, metadata={"status_kind": status_kind}, visibility="channel", network=workspace_id)
        dm = await _post_assistant_reply(db, workspace, event, only_if_unanswered=only_if_unanswered)
        if dm is not None:
            await asyncio.to_thread(_tell_about_posted, workspace_id, dm)
        return

    route = _reply_route(channel_target, trigger_source)
    if route is None:
        logger.warning("cloud_agent: refusing address-targeted response without trigger source")
        return
    reply_target, reply_visibility = route

    payload: dict = {
        "content": content,
        "message_type": "chat",
    }
    if attachments:
        payload["attachments"] = attachments

    metadata: dict = {"cloud_agent_depth": depth + 1, "status_kind": status_kind}
    if in_reply_to:
        metadata["in_reply_to"] = in_reply_to
    if explicit_targets is not None:
        metadata["explicit_targets"] = list(explicit_targets)
    if extra_metadata:
        # Stored with the message, for the caller to find it again (bot_post's retry key).
        metadata.update({k: v for k, v in extra_metadata.items() if k not in metadata})
    event = Event(
        type="workspace.message.posted",
        source=f"openagents:{agent_name}",
        target=reply_target,
        payload=payload,
        metadata=metadata,
        visibility=reply_visibility,
        network=workspace_id,
    )

    context = EventContext(
        network_id=workspace_id,
        agent_address=event.source,
        db=db,
        workspace=workspace,
        token=workspace.password_hash,
    )
    if dispatch_room_mentions:
        context.extra["route_room_mentions"] = True

    try:
        post = _post_direct_reply if reply_visibility == "direct" else _post_room_reply
        result = await post(event, context, item=in_reply_to)
    except EventRejected as exc:
        logger.warning("cloud_agent: response event rejected: %s", exc.reason)
        return

    if not isinstance(result, HostedPost):
        return
    from app.business.room_messages import AppendedRoomMessage
    from app.services.event_delivery import event_payload

    posted = result.posted
    snapshot = event_payload(posted.message)
    if reply_visibility == "direct":
        await _follow_up_cloud_reply(result.watches, workspace_id, snapshot)
        return
    if isinstance(posted, AppendedRoomMessage) and posted.classify_task:
        await _classify_task_post(posted.message)
    await _follow_up_cloud_reply(result.watches, workspace_id, snapshot, dispatch_room_mentions, explicit_targets)
    if isinstance(posted, AppendedRoomMessage) and posted.route_completion:
        await _route_room_completion(posted.message)


async def _follow_up_cloud_reply(watches: WatchFollowUp, workspace_id, snapshot, dispatch_room_mentions=False,
                                 explicit_targets=None):
    # If this reply lands in a workflow thread, advance the run. Cloud replies
    # use the bound posting operations directly, so the
    # route's advance hook never sees them. advance_workflow is a no-op when the
    # channel has no active run; run it off the event loop so we don't block.
    try:
        from app.services.workflow import advance_workflow

        wf_event = {
            name: snapshot[name] for name in ("target", "source", "payload", "metadata")
        }
        _followup_executor.submit(
            advance_workflow,
            workspace_id,
            wf_event,
        )
    except Exception:
        logger.warning("cloud_agent: failed to schedule workflow advance", exc_info=True)

    # Cloud replies bypass POST /v1/events, so the route's Slack/Telegram
    # relay hook never sees them either — schedule it here the same way.
    try:
        from app.services.integrations import relay_for_event

        _followup_executor.submit(
            relay_for_event,
            workspace_id,
            snapshot,
        )
    except Exception:
        logger.warning("cloud_agent: failed to schedule integration relay", exc_info=True)

    # Same story for agent watches: a cloud agent's reply in a watched thread
    # must wake the watcher exactly like a node agent's reply does.
    try:
        _followup_executor.submit(
            watches.wake_watchers,
            workspace_id,
            WatchItem.from_event(snapshot),
        )
    except Exception:
        logger.warning("cloud_agent: failed to schedule watch notify", exc_info=True)

    # Cloud replies do not pass through the HTTP endpoint's background
    # dispatch hook. Continue the server-authorized chain here as well.
    # Room completion owns its persisted per-request handoff limit.
    if dispatch_room_mentions and explicit_targets and set(explicit_targets).intersection(
        snapshot["metadata"].get("target_agents") or []
    ):
        # Queue after commit so an answering webhook can return before the next
        # bot runs. Explicit MCP room mentions start a new addressed request.
        _cloud_executor.submit(_run_cloud_invocation, workspace_id, snapshot)
    elif _coordinated_handoff(snapshot["metadata"]):
        await invoke_cloud_agents(workspace_id, {k: v for k, v in snapshot.items() if k != "visibility"})


async def _post_error_message(
    workspace_id: str,
    event_data: dict,
    agent_name: str,
    error_text: str,
) -> None:
    """Post an error message to the channel on behalf of the cloud agent.

    Opens its own short-lived DB session so a stale connection from a
    long-running API call cannot prevent the error from reaching the user.
    """
    err_db = SessionLocal()
    try:
        await _post_response(
            err_db,
            workspace_id,
            event_data.get("target", ""),
            agent_name,
            f"[Error] {error_text}",
            depth=0,
            status_kind="failed", in_reply_to=event_data.get("id"),
        trigger_source=event_data.get("source"),
        )
    except Exception:
        logger.exception("cloud_agent: failed to post error message for %s", agent_name)
    finally:
        err_db.close()
