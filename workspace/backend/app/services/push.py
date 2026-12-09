# -*- coding: utf-8 -*-
"""
Push delivery to mobile devices (iOS + Android).

Who is told about a posted message is decided in Business Logic
(`app/business/post_audience.py`). This module only delivers:

  - `RoomPushDevices.push`: a room push the decision chose, to the devices of
    its recipients;
  - `fanout_for_notification`: an inbox notification (`services/notify.py`),
    to its addressee's devices (or every device for a legacy workspace-wide one).

Both keep the per-device preference gate: each registration may carry the
notification preferences the user set on their phone (`device_tokens.prefs`).
The reason maps to one switch; a device whose switch is off is dropped. A
NULL/absent `prefs` means "everything on".

Transport: FCM for every registration except raw APNs tokens
(`device_type == "apns"`), which go straight to Apple.

Failure handling: tokens rejected as Unregistered / SenderIdMismatch /
InvalidArgument are pruned from `device_tokens`. Send failures are logged
but never raised back to the work that triggered them.
"""

import logging
import re

from sqlalchemy import or_, select

from app.business.post_audience import RoomPush, push_sender
from app.database import SessionLocal
from app.models import Channel, DeviceToken, User, WorkspaceCollaborator, WorkspaceMember
from app.services import apns_client
from app.services.fcm_client import PushAlert, send_push

logger = logging.getLogger(__name__)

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
    Which sender a push names is Business Logic's `push_sender`.
    """
    out: dict[str, str] = {}
    sender = push_sender(source, sender_email)
    try:
        if sender is not None and sender.kind == "bot":
            member = db.execute(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name == sender.id
                )
            ).scalars().first()
            out = {
                "sender_kind": "bot",
                "sender_id": sender.id,
                "sender_name": (member.display_name if member is not None and member.display_name else sender.id),
                "sender_picture": _sendable_picture(member.avatar if member is not None else None),
            }
        elif sender is not None:
            email = sender.id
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


class RoomPushDevices:
    """Deliver the room push Business Logic decided on, after commit."""

    def push(self, workspace: str, push: RoomPush) -> None:
        try:
            deliver_room_push(workspace, push)
        except Exception as e:
            # The message is already committed; a lost push must not undo anything.
            logger.warning("push: room push failed for workspace=%s: %s", workspace, e)


def deliver_room_push(workspace_id: str, push: RoomPush) -> None:
    message = push.message
    event = {"id": message.id, "type": message.type, "source": message.source,
             "target": message.target, "payload": message.payload}
    db = SessionLocal()
    try:
        token_query = select(DeviceToken).where(
            DeviceToken.workspace_id == workspace_id, DeviceToken.user_email.in_(push.recipients),
        )
        if push.sender_email:
            # A person is never pushed about their own post.
            token_query = token_query.where(DeviceToken.user_email != push.sender_email)
        tokens: list[DeviceToken] = db.execute(token_query).scalars().all()
        if not tokens:
            return

        # Per-device preference gate. Done here rather than in SQL because
        # "key absent → allowed" is awkward to express as a JSONB predicate
        # and the token list per workspace is small.
        wanted = [t for t in tokens if _prefs_allow(t.prefs, push.reason)]
        muted = len(tokens) - len(wanted)
        if not wanted:
            logger.info(
                "push: skipped reason=%s workspace=%s — all %d device(s) muted it",
                push.reason, workspace_id, len(tokens),
            )
            return

        data = _build_data_payload(event, push.reason)
        data.update(sender_fields(db, workspace_id, message.source, push.sender_email, data.get("channel", "")))
        alert = _build_alert(event, push.reason, data.get("sender_name"))
        # Which workspace (team) it belongs to: a phone signed in to several
        # opens the right one on tap.
        data["workspace_id"] = str(workspace_id)

        # firebase-admin's messaging API is synchronous; this runs after
        # commit on a worker thread, never on the event loop.
        dead = send_to_devices(wanted, alert, data, db=db)
        if dead:
            _prune_dead_tokens(db, wanted, dead)
        logger.info(
            "push: sent reason=%s workspace=%s scope=#%s[%d] tokens=%d muted=%d dead=%d types=%s",
            push.reason, workspace_id, data.get("channel", ""), len(push.recipients), len(wanted), muted, len(dead),
            ",".join(sorted({str(t.device_type or "?") for t in wanted})),
        )
    finally:
        db.close()


def fanout_for_notification(notification: dict) -> None:
    """Push an inbox notification (`services/notify.notify`) to the workspace.

    The record exists because a producer decided a person needs to know. An
    addressed notification (`recipient_email` set) goes only to that person's
    devices; a workspace-wide one (legacy, no addressee) goes to every device
    registered to the workspace. The sender's own devices are skipped when the
    sender is a known person.

    What does still apply is the per-device preference gate — a device whose
    switch for this reason is off is dropped, exactly as for a room push.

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
