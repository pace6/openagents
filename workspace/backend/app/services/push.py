# -*- coding: utf-8 -*-
"""
Push-notification fan-out for mobile clients (iOS + Android).

Wired into `routers/events.py` via FastAPI BackgroundTasks:
on every `POST /v1/events`, after the response is sent, this module decides
whether the event warrants a push, looks up registered device tokens for the
workspace, and dispatches through Firebase Cloud Messaging. Both platforms
go through FCM — `device_type` is carried in logs for triage only, never
used to pick a transport.

Filtering rules (see `_should_push`):
  - workspace.message.posted, content contains @<agent-name> or a human
    collaborator's name → push (mention)
  - a message carrying the structured `status_kind` marker → push
    (task_completed / error), regardless of message_type
  - workspace.message.posted, agent type=chat → push as task_completed
    (including replies from older connectors without status_kind)
  - workspace.message.posted, human type=chat → push as chat
  - workspace.message.posted, type=status, content matches a TERMINAL
    pattern (stopped / stopping failed / session restarted / restart
    failed) → push
  - everything else → skip

Per-device filtering: each registration may carry the notification
preferences the user set on their phone (`device_tokens.prefs`). The reason
above maps to one switch; a device whose switch is off is dropped from the
recipient list. A NULL/absent `prefs` means "everything on".

There is a second entry point, `fanout_for_notification`, for the workspace
inbox (`services/notify.py`). It skips the classifier entirely — an inbox
record exists precisely because a producer decided a person must be told —
and keeps only the per-device preference gate.

Failure handling: tokens FCM rejects as Unregistered / SenderIdMismatch /
InvalidArgument are pruned from `device_tokens`. Send failures are logged
but never raised back to the request that triggered them.
"""

import logging
import re

from sqlalchemy import or_, select

from app.database import SessionLocal
from app.models import Channel, ChannelHumanMember, DeviceToken, User, Workspace, WorkspaceCollaborator, WorkspaceMember
from app.services import apns_client
from app.services.fcm_client import PushAlert, send_push

# `device_type` of a registration whose token is a raw APNs device token
# (an app with no Firebase SDK, such as Erawan's Pixel Team). Those go
# straight to Apple; every other registration is an FCM token.
APNS_DEVICE_TYPE = "apns"


def send_to_devices(devices: list[DeviceToken], alert: PushAlert, data: dict, db=None) -> list[str]:
    """Send to each device through its own transport; return the dead tokens.

    With `db`, an iPhone gets the number for its app icon too: what waits for
    the person the device belongs to (services/badge.py). A device in its
    quiet hours (services/quiet_hours.py) gets the same push silently, with
    `quiet: "1"` in its data so an open app does not ring either."""
    from dataclasses import replace

    from app.services.quiet_hours import quiet_now

    reason = (data or {}).get("reason")
    quiet = [d for d in devices if quiet_now(getattr(d, "prefs", None), reason)]
    loud = [d for d in devices if d not in quiet]
    dead: list[str] = []
    if loud:
        dead += _send_to_devices(loud, alert, data, db)
    if quiet:
        dead += _send_to_devices(quiet, replace(alert, quiet=True), {**(data or {}), "quiet": "1"}, db)
    return dead


def _send_to_devices(devices: list[DeviceToken], alert: PushAlert, data: dict, db=None) -> list[str]:
    apns = [d for d in devices if (d.device_type or "") == APNS_DEVICE_TYPE]
    fcm = [d.fcm_token for d in devices if (d.device_type or "") != APNS_DEVICE_TYPE]
    dead: list[str] = []
    if fcm:
        dead += send_push(fcm, alert, data)[1]
    by_person: dict = {}
    for d in apns:
        by_person.setdefault((getattr(d, "user_email", None) or "").strip().lower(), []).append(d.fcm_token)
    for email, tokens in by_person.items():
        badge = None
        if db is not None and email:
            try:
                from app.services.badge import badge_for
                badge = badge_for(db, email)
            except Exception:  # a push goes out even when the count cannot be read
                logger.warning("push: no badge count for a device", exc_info=True)
        dead += (apns_client.send_push(tokens, alert, data, badge=badge) if badge is not None
                 else apns_client.send_push(tokens, alert, data))[1]
    return dead
from app.services.message_identity import human_sender_email

logger = logging.getLogger(__name__)

# Mirrors the Swift client's isTerminalStatus (WorkspaceStore.swift) —
# session-control terminal phrases only. Case-insensitive substring match.
#
# An earlier version of this list also included the natural-English verbs
# "completed" / "done" / "failed" / "error" so an adapter's free-form
# "Task completed" status would push. In practice agents post tool-call
# messages as message_type=status with content like `Bash › for f in ...; do
# ...; done | head` — the bash `done` keyword tripped the substring filter
# and every for-loop fired a push. The 4 verbs were dropped; if we ever
# need a real "agent completed" signal, prefer a structured field over
# substring matching.
_TERMINAL_STATUS_PATTERNS = (
    "stopped",
    "stopping failed",
    "session restarted",
    "restart failed",
)

# Belt-and-suspenders against the narrow patterns above incidentally
# matching inside tool-call args. Status messages whose content starts
# with one of these shapes are intermediate process output — never push.
#   • `<ToolName> › <args>` — current adapter format (Bash, Edit, Read,
#     mcp__X__Y, ToolSearch, TodoWrite, WebFetch, Skill, …)
#   • `**Using tool:**` / `**Running:**` / `**Editing:**` / `**Thinking:**`
#     — legacy adapter markdown markers (see StepParser.swift)
#   • placeholder / process strings the runtime emits between steps
_TOOL_CALL_MARKER_RE = re.compile(
    r"^(?:[A-Za-z_][\w\-]*\s*›|\*\*(?:Using tool|Running|Editing|Thinking):\*\*"
    r"|thinking\.{3}?$|Compacting conversation|processing queued message"
    r"|message queued)",
    re.IGNORECASE,
)


def _is_intermediate_step(content: str) -> bool:
    return bool(_TOOL_CALL_MARKER_RE.match(content.lstrip()))


_MENTION_RE = re.compile(r"@([\w][\w\-_]{0,63})")

# The structured "this turn is over" marker — the real signal the comment on
# _TERMINAL_STATUS_PATTERNS says to prefer over matching English words in
# free-form text. Producers set `status_kind` in either the event payload or
# the event metadata: metadata is what agent-connector's
# sendMessage(..., {metadata}) writes, payload is the natural place for
# anything POSTing /v1/events by hand, so both are read. Agent chat without
# this field uses the visible-reply fallback in `_should_push` below.
_COMPLETED_STATUS_KINDS = frozenset({"completed", "complete", "succeeded", "success", "finished"})
_FAILED_STATUS_KINDS = frozenset({"failed", "error", "errored", "cancelled", "canceled"})


def _structured_status_kind(event: dict) -> str:
    """Read the explicit lifecycle marker, '' when the producer sent none."""
    for container in (event.get("payload"), event.get("metadata")):
        if isinstance(container, dict):
            kind = container.get("status_kind")
            if kind:
                return str(kind).strip().lower()
    return ""


# Which notification-preference switch (the mobile app's Notifications
# screen, `notification_prefs.dart`) gates each push reason. A reason absent
# from this table is never suppressed. `approvals` is produced by the inbox
# path (`services/notify.py`) for the two states that genuinely wait on a
# person: a card moved to Need Input, and a workflow parked on a human step.
_REASON_PREF_KEY = {
    "mention": "mentions",
    "chat": "allMessages",
    "status": "taskCompletions",
    "task_completed": "taskCompletions",
    "error": "agentErrors",
    "approval": "approvals",
}


def _prefs_allow(prefs, reason: str) -> bool:
    """Whether a device with these prefs wants a push for `reason`.

    Missing prefs, a missing key, or a non-dict value all mean "yes": the
    column is nullable for back-compat with clients registered before it
    existed, and a half-populated map should not silence a device.
    """
    if not isinstance(prefs, dict):
        return True
    key = _REASON_PREF_KEY.get(reason)
    if key is None:
        return True
    value = prefs.get(key)
    if value is None:
        return True
    return bool(value)


def _content_of(event: dict) -> str:
    payload = event.get("payload") or {}
    content = payload.get("content")
    return str(content) if content else ""


# A notification shows text as it is, so a message written in markdown (most
# bots' answers) showed its ** and ` (pixel-team #150). What is left: the
# words, a link's text, "• " for a list's dash, one line per line.
_MD_RULES = [
    (re.compile(r"^\s*(```|~~~).*$", re.M), ""),  # code fences
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"\1"),  # images
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),  # links
    (re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1"), r"\2"),  # bold
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"), r"\1"),  # strikethrough
    (re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])"), r"\1"),  # *italic*
    (re.compile(r"`+([^`\n]*)`+"), r"\1"),  # inline code
    (re.compile(r"^\s{0,3}#{1,6}\s+", re.M), ""),  # headings
    (re.compile(r"^\s{0,3}>\s?", re.M), ""),  # quotes
    (re.compile(r"^\s*[-*+]\s+(?:\[[ xX]\]\s+)?", re.M), "• "),  # list items
    (re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$", re.M), ""),  # rules
]


def plain_text(text: str) -> str:
    """A message's markdown as the plain text a notification can show."""
    out = str(text or "")
    for rule, to in _MD_RULES:
        out = rule.sub(to, out)
    lines = (" ".join(line.split()) for line in out.splitlines())
    return "\n".join(line for line in lines if line).strip()


def _message_type_of(event: dict) -> str:
    payload = event.get("payload") or {}
    return str(payload.get("message_type") or "chat")


def _source_kind(event: dict) -> str:
    """Return 'agent' / 'human' based on the event's source prefix."""
    src = str(event.get("source") or "")
    if src.startswith("openagents:"):
        return "agent"
    if src.startswith("human:"):
        return "human"
    return "other"


def _is_terminal_status(content: str) -> bool:
    lower = content.lower()
    return any(pat in lower for pat in _TERMINAL_STATUS_PATTERNS)


def _extract_mentions(content: str) -> set[str]:
    return {m.group(1).lower() for m in _MENTION_RE.finditer(content or "")}


def _should_push(
    event: dict,
    workspace_agent_names: set[str],
    workspace_human_keys: dict[str, str] | None = None,
) -> tuple[bool, str, str | None]:
    """Decide whether `event` warrants a push.

    Returns (should_push, reason, mention_target_email). `reason` tags
    the notification's `data` payload so the iOS app can render
    different sounds/categories later. `mention_target_email` is set
    only when a `@name` resolves to a specific human collaborator —
    the fan-out then scopes its `device_tokens` query by that email so
    we wake up just that person's devices, not the whole workspace.

    `workspace_human_keys` maps lowercased mention candidates (display
    name slug, email local-part) → that human's email.
    """
    if event.get("type") != "workspace.message.posted":
        return False, "", None

    msg_type = _message_type_of(event)
    content = _content_of(event)
    source_kind = _source_kind(event)

    # Intermediate process output (thinking, tool calls, Compacting …) is
    # never push-worthy — not even when it incidentally contains "@name"
    # (e.g. `grep "@bary" file.md` inside a Bash › status, or an agent's
    # thinking text "I should ask @bary about this"). Short-circuit before
    # any other classification.
    if msg_type == "thinking" or _is_intermediate_step(content):
        return False, "", None

    # Mentions take priority — applies to both chat and status, agent or
    # human. Agent-name match → broadcast within the workspace as before.
    # Human-name match → scope to that human's device tokens.
    mentions = _extract_mentions(content)
    if mentions:
        if mentions & {n.lower() for n in workspace_agent_names}:
            return True, "mention", None
        if workspace_human_keys:
            for m in mentions:
                if m in workspace_human_keys:
                    return True, "mention", workspace_human_keys[m]

    # Explicit lifecycle markers beat every heuristic below. This is the
    # structured "agent finished the task" signal the substring list above
    # was deliberately stripped of: an adapter's final answer carries
    # status_kind=completed, so it pushes under `taskCompletions` even for
    # a user who has the `allMessages` firehose switched off.
    status_kind = _structured_status_kind(event)
    if status_kind in _COMPLETED_STATUS_KINDS:
        return True, "task_completed", None
    if status_kind in _FAILED_STATUS_KINDS or msg_type == "error":
        return True, "error", None

    if msg_type == "chat":
        # Older connectors posted the final answer as plain chat, without a
        # status_kind marker. Treat an agent's visible reply as a completion
        # so the default mobile prefs (allMessages off, taskCompletions on)
        # still notify its channel members. Human chat retains the ordinary
        # allMessages gate. Intermediate agent output was filtered above.
        if source_kind == "agent":
            return True, "task_completed", None
        return True, "chat", None

    if msg_type in ("status", "thinking"):
        # Per-decision: only push on TERMINAL state transitions so we don't
        # flood on every "thinking" heartbeat. Tool-call / process status
        # messages (Bash › …, Compacting …, thinking…) short-circuit
        # before the substring check so a literal "stopped" inside bash
        # args can't trip a push.
        if _is_intermediate_step(content):
            return False, "", None
        if _is_terminal_status(content):
            return True, "status", None
        return False, "", None

    return False, "", None


def _build_alert(event: dict, reason: str, name: str | None = None) -> PushAlert:
    """Build the user-visible title + body of the notification, in Thai (the team's language)."""
    source = str(event.get("source") or "")
    sender_name = name or (source.split(":", 1)[1] if ":" in source else source)

    if reason == "mention":
        title = f"{sender_name} พูดถึงคุณ"
    elif reason == "task_completed":
        title = f"{sender_name} ทำเสร็จแล้ว"
    elif reason == "error":
        title = f"{sender_name} ติดปัญหา"
    else:  # chat / status
        title = sender_name

    body = plain_text(_content_of(event))
    if len(body) > 240:
        body = body[:237] + "…"
    if not body:
        body = "(no content)"

    target = str(event.get("target") or "")
    channel = target[len("channel/"):] if target.startswith("channel/") else ""
    return PushAlert(title=title, body=body, thread_id=channel or None)


def _build_data_payload(event: dict, reason: str) -> dict[str, str]:
    """Build the FCM `data` map delivered alongside the notification.

    Surfaces as `RemoteMessage.data` on Android and as siblings of `aps` in
    `UNNotification.request.content.userInfo` on iOS. FCM rejects non-string
    values for the whole request, so everything is stringified here (and
    again defensively in fcm_client).
    """
    target = str(event.get("target") or "")
    channel = target[len("channel/"):] if target.startswith("channel/") else ""
    return {
        "reason": reason,
        "channel": channel,
        "event_id": str(event.get("id") or ""),
        "event_type": str(event.get("type") or ""),
        "source": str(event.get("source") or ""),
    }


def _sendable_picture(value) -> str:
    """A picture a phone can draw from a push: "beam:<seed>" or an https URL.

    A data: URL is too big for a push (APNs takes 4 KB in all), so it is
    "none": the phone shows the sender's initials, not a face that is not theirs.
    """
    v = str(value or "").strip()
    if not v:
        return ""
    if (v.startswith("beam:") or v.startswith("https://")) and len(v) <= 512:
        return v
    return "none"


def sender_fields(db, workspace_id: str, source: str, sender_email: str | None = None, channel_name: str = "") -> dict[str, str]:
    """Who sent a message, for the picture on the phone's notification.

    Pixel Team's iOS app (targets/notification-service, pixel-team #147)
    draws the sender's face from these: `sender_kind` person or bot,
    `sender_id` the email or the bot's name, `sender_name`, `sender_picture`
    (`_sendable_picture`) and, in a room, `room_title`. Empty when the sender
    is neither (a routine, the system): the notification keeps the app's icon.
    """
    out: dict[str, str] = {}
    kind, _, ident = str(source or "").partition(":")
    try:
        if kind == "openagents" and ident:
            member = db.execute(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name == ident
                )
            ).scalars().first()
            out = {
                "sender_kind": "bot",
                "sender_id": ident,
                "sender_name": (member.display_name if member is not None and member.display_name else ident),
                "sender_picture": _sendable_picture(member.avatar if member is not None else None),
            }
        else:
            email = str(sender_email or (ident if kind == "human" else "")).strip().lower()
            if "@" in email:
                user = db.execute(select(User).where(User.email == email)).scalars().first()
                collaborator = db.execute(
                    select(WorkspaceCollaborator.display_name).where(
                        WorkspaceCollaborator.workspace_id == workspace_id, WorkspaceCollaborator.email == email
                    )
                ).scalar()
                name = collaborator or (user.display_name if user is not None else None) or email.split("@", 1)[0]
                out = {
                    "sender_kind": "person",
                    "sender_id": email,
                    "sender_name": name,
                    "sender_picture": _sendable_picture(user.avatar_url if user is not None else None),
                }
        if out and channel_name and not channel_name.startswith("dm:"):
            title = db.execute(
                select(Channel.title).where(Channel.workspace_id == workspace_id, Channel.name == channel_name)
            ).scalar()
            if title:
                out["room_title"] = str(title)[:120]
    except Exception as e:  # A picture is never worth a lost push.
        logger.warning("push: sender of %s not found: %s", source, e)
        return {}
    return out


def _workspace_agent_names(db, workspace_id: str) -> set[str]:
    rows = db.execute(
        select(WorkspaceMember.agent_name).where(WorkspaceMember.workspace_id == workspace_id)
    ).scalars().all()
    return set(rows)


def _workspace_human_keys(db, workspace_id: str) -> dict[str, str]:
    """Build the mention-resolution table for humans in this workspace.

    Maps every plausible thing a person might type after `@` to that
    human's email. Two keys are generated per collaborator:

      • `email-local-part` — e.g. `bary@peakmojo.com` → "bary".
      • `display_name_slug` — e.g. "Bary Huang" → "bary-huang",
        falling back to "bary" (the first word lowercased) so the most
        common shorthand also resolves.

    Last write wins on key collisions, which is fine: the value points
    at an email and that's all we need to scope device tokens.
    """
    keys: dict[str, str] = {}
    # v1.1 members (membership rows → users) first, then legacy collaborator
    # rows, so a collaborator's roster display name wins on collisions.
    from app.models import User, WorkspaceMembership
    rows = list(db.execute(
        select(User.email, User.display_name)
        .join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
        .where(WorkspaceMembership.workspace_id == workspace_id)
    ).all())
    rows += list(db.execute(
        select(WorkspaceCollaborator.email, WorkspaceCollaborator.display_name)
        .where(WorkspaceCollaborator.workspace_id == workspace_id)
    ).all())
    import re as _re
    for email, display_name in rows:
        if not email:
            continue
        email_l = email.strip().lower()
        local = email_l.split("@", 1)[0]
        if local:
            keys[local] = email_l
        if display_name:
            cleaned = display_name.strip().lower()
            if cleaned:
                # Whole-name slug (spaces → hyphens, drop non-word/hyphen)
                slug = _re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
                if slug:
                    keys[slug] = email_l
                # First word — most common shorthand ("@bary" for "Bary Huang")
                first = cleaned.split()[0]
                if first:
                    keys[first] = email_l
    return keys


def fanout_for_event(workspace_id: str, event: dict) -> None:
    """Entry point for the BackgroundTasks hook. Opens its own DB session
    (the request's session is closed by the time this runs)."""
    try:
        _fanout_impl(workspace_id, event)
    except Exception as e:
        # Never let push send failures propagate — the event has already
        # been committed; we don't want background-task exceptions to
        # corrupt anything downstream.
        logger.warning("push: fanout failed for workspace=%s: %s", workspace_id, e)


def _channel_name_from_target(event: dict) -> str:
    target = str(event.get("target") or "")
    return target[len("channel/"):] if target.startswith("channel/") else ""


def _channel_human_emails(db, workspace_id: str, channel_name: str) -> set[str]:
    """Return the lowercased emails of humans who have joined this channel.

    Room posting inserts a row the first time
    someone with a `sender_email` posts in the channel, so a Slack-style
    "you've participated → you're a member" model holds.
    """
    if not channel_name:
        return set()
    from app.models import Channel
    rows = db.execute(
        select(ChannelHumanMember.user_email)
        .join(Channel, Channel.id == ChannelHumanMember.channel_id)
        .where(
            Channel.workspace_id == workspace_id,
            Channel.name == channel_name,
        )
    ).scalars().all()
    return {e for e in rows if e}


def _sender_email_for(event: dict) -> str | None:
    """The signed-in sender's email if they identified themselves on the
    chat post — used to skip pushing back to their own devices.
    """
    if _source_kind(event) != "human":
        return None
    return human_sender_email(event.get("payload"), event.get("metadata"))


def _fanout_impl(workspace_id: str, event: dict) -> None:
    db = SessionLocal()
    try:
        from app.services.issue_notifications import notify_issue_completion
        from app.services.people_notify import notify_people_for_event

        addressed = set()
        if (_source_kind(event) == "agent" and event.get("type") == "workspace.message.posted"
                and _message_type_of(event) == "chat"):
            workspace = db.get(Workspace, workspace_id)
            if workspace is not None:
                addressed = notify_people_for_event(db, workspace, event)
        if notify_issue_completion(db, workspace_id, event, addressed=addressed):
            db.commit()
            return  # Addressed inbox notification also sends the phone push.
        if addressed:
            return  # The addressed notification owns delivery, even when the message also calls a bot.
        agent_names = _workspace_agent_names(db, workspace_id)
        human_keys = _workspace_human_keys(db, workspace_id)
        should, reason, mention_target_email = _should_push(
            event, agent_names, human_keys,
        )
        if not should:
            return

        sender_email = _sender_email_for(event)
        token_query = select(DeviceToken).where(DeviceToken.workspace_id == workspace_id)

        if mention_target_email:
            # Mention resolved only to people: `services/people_notify` files an
            # addressed inbox notification for each mentioned person who can
            # see the thread and pushes through `fanout_for_notification`.
            # Pushing here as well would double-buzz them (and would skip the
            # private-thread access check), so the event path stays quiet.
            logger.info(
                "push: skipped event-path mention push workspace=%s — "
                "handled by people_notify", workspace_id,
            )
            return
        else:
            # Chat / status path — scope to humans who have joined *this*
            # channel via implicit Slack-style membership. Skip the
            # sender's own devices so they don't get notified about their
            # own message.
            channel_name = _channel_name_from_target(event)
            channel_humans = _channel_human_emails(db, workspace_id, channel_name)
            if sender_email:
                channel_humans.discard(sender_email)
            if not channel_humans:
                logger.info(
                    "push: skipped reason=%s workspace=%s — no channel members",
                    reason, workspace_id,
                )
                return
            token_query = token_query.where(DeviceToken.user_email.in_(channel_humans))
            scope_label = f"#{channel_name}[{len(channel_humans)}]"

        # Mention events use a different recipient path from ordinary chat,
        # but a human should never receive a push for their own post there
        # either (notably when they address an agent with @agent-name).
        if sender_email:
            token_query = token_query.where(DeviceToken.user_email != sender_email)

        tokens: list[DeviceToken] = db.execute(token_query).scalars().all()
        if not tokens:
            return

        # Per-device preference gate. Done here rather than in SQL because
        # "key absent → allowed" is awkward to express as a JSONB predicate
        # and the token list per workspace is small.
        wanted = [t for t in tokens if _prefs_allow(t.prefs, reason)]
        muted = len(tokens) - len(wanted)
        if not wanted:
            logger.info(
                "push: skipped reason=%s workspace=%s — all %d device(s) muted it",
                reason, workspace_id, len(tokens),
            )
            return

        data = _build_data_payload(event, reason)
        data.update(sender_fields(db, workspace_id, str(event.get("source") or ""), sender_email, data.get("channel", "")))
        alert = _build_alert(event, reason, data.get("sender_name"))
        # Which workspace (team) it belongs to: a phone signed in to several
        # opens the right one on tap.
        data["workspace_id"] = str(workspace_id)

        # firebase-admin's messaging API is synchronous. That is fine — and
        # deliberate: this function is a plain `def` handed to FastAPI
        # BackgroundTasks, which Starlette runs in a threadpool, so the
        # blocking HTTP call never touches the event loop. Do not "fix"
        # this by wrapping it in asyncio.run().
        token_strings = [t.fcm_token for t in wanted]
        dead = send_to_devices(wanted, alert, data, db=db)

        if dead:
            _prune_dead_tokens(db, wanted, dead)
        logger.info(
            "push: sent reason=%s workspace=%s scope=%s tokens=%d muted=%d dead=%d types=%s",
            reason, workspace_id, scope_label, len(token_strings), muted, len(dead),
            ",".join(sorted({str(t.device_type or "?") for t in wanted})),
        )
    finally:
        db.close()


def fanout_for_notification(notification: dict) -> None:
    """Push an inbox notification (`services/notify.notify`) to the workspace.

    The other entry point, `fanout_for_event`, has to work out whether an event
    is worth a push at all and who it concerns. Neither question arises here:
    the record exists because a producer decided a person needs to know. An
    addressed notification (`recipient_email` set) goes only to that person's
    devices; a workspace-wide one (legacy, no addressee) goes to every device
    registered to the workspace. The sender's own devices are skipped when the
    sender is a known person.

    What does still apply is the per-device preference gate — a device whose
    switch for this reason is off is dropped, exactly as in the event path.

    `data.notification_id` is the part that makes a tap useful: it lets the app
    open this notification's detail screen, falling back to the thread when the
    build predates that screen. Callers get the same `channel` key either way,
    so an older client keeps routing to the thread as it always did.
    """
    workspace_id = str(notification.get("workspace_id") or "")
    if not workspace_id:
        return
    reason = str(notification.get("reason") or "task_completed")

    recipient = str(notification.get("recipient_email") or "").strip().lower()
    sender = str(notification.get("sender_email") or "").strip().lower()

    db = SessionLocal()
    try:
        token_query = select(DeviceToken).where(DeviceToken.workspace_id == workspace_id)
        if recipient:
            # Addressed notification (DM, mention, owner question …): only the
            # recipient's devices. Workspace-wide (legacy) rows keep the
            # every-device behaviour below.
            token_query = token_query.where(DeviceToken.user_email == recipient)
        if sender:
            # NULL-safe: devices registered without an email still receive
            # workspace-wide notifications.
            token_query = token_query.where(
                or_(DeviceToken.user_email.is_(None), DeviceToken.user_email != sender)
            )
        tokens: list[DeviceToken] = db.execute(token_query).scalars().all()
        if not tokens:
            return

        wanted = [t for t in tokens if _prefs_allow(t.prefs, reason)]
        muted = len(tokens) - len(wanted)
        if not wanted:
            logger.info(
                "push: skipped notification reason=%s workspace=%s — all %d "
                "device(s) muted it",
                reason, workspace_id, len(tokens),
            )
            return

        channel = str(notification.get("channel_name") or "")
        body = plain_text(notification.get("message") or "")
        if len(body) > 240:
            body = body[:237] + "…"
        alert = PushAlert(
            title=str(notification.get("title") or "").strip() or "Notification",
            body=body or "(no content)",
            thread_id=channel or None,
        )
        data = {
            "reason": reason,
            "channel": channel,
            "notification_id": str(notification.get("id") or ""),
            "workspace_id": workspace_id,
            # What the notification is about, e.g. the approval request it
            # asks a decision on, so a tap can open that and not the inbox.
            "action_ref": str(notification.get("action_ref") or ""),
            "event_id": "",
            "event_type": "workspace.notification",
            "source": str(notification.get("source") or ""),
        }
        if reason in ("mention", "chat"):
            data.update(sender_fields(db, workspace_id, data["source"], sender or None, channel))

        token_strings = [t.fcm_token for t in wanted]
        dead = send_to_devices(wanted, alert, data, db=db)
        if dead:
            _prune_dead_tokens(db, wanted, dead)
        logger.info(
            "push: sent notification=%s reason=%s workspace=%s tokens=%d "
            "muted=%d dead=%d",
            notification.get("id"), reason, workspace_id, len(token_strings),
            muted, len(dead),
        )
    finally:
        db.close()


def _prune_dead_tokens(db, tokens: list[DeviceToken], dead_token_strings: list[str]) -> None:
    """Delete DeviceToken rows whose FCM token was rejected as dead.

    `dead_token_strings` is the subset returned by `fcm_client.send_push`
    that FCM flagged as Unregistered / SenderIdMismatch / InvalidArgument —
    those devices have uninstalled, rotated their token, or belong to a
    different Firebase project.
    """
    dead_set = set(dead_token_strings)
    invalid_ids = [t.id for t in tokens if t.fcm_token in dead_set]
    if not invalid_ids:
        return
    db.query(DeviceToken).filter(DeviceToken.id.in_(invalid_ids)).delete(
        synchronize_session=False
    )
    db.commit()
    logger.info("push: pruned %d dead token(s)", len(invalid_ids))
