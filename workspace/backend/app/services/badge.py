# -*- coding: utf-8 -*-
"""
The number on the app's icon (Pixel Team): what waits for this person, across
every team they are in. Unread @mentions and direct messages from people, and
approval requests still pending that were put to them; the same things the
app's home shows as "ถึงคุณ" and "รอคุณ".

Sent with every iPhone push (apns_client, `aps.badge`) and read by the app
(GET /v1/account/badge) to set the icon itself when it opens or a person
reads something, since a push never comes to take the number down.
"""

from sqlalchemy import func, select

UNREAD_KINDS = ("mention", "dm")
MOST = 999


def badge_for(db, email: str) -> int:
    from app.models import ApprovalRequest, NotificationRecord
    email = (email or "").strip().lower()
    if not email:
        return 0
    unread = db.execute(select(func.count()).select_from(NotificationRecord).where(
        NotificationRecord.recipient_email == email,
        NotificationRecord.status == "active",
        NotificationRecord.is_read.is_(False),
        NotificationRecord.kind.in_(UNREAD_KINDS),
    )).scalar() or 0
    pending = db.execute(select(func.count(func.distinct(ApprovalRequest.id))).select_from(NotificationRecord).join(
        ApprovalRequest, ApprovalRequest.id == NotificationRecord.action_ref,
    ).where(
        NotificationRecord.recipient_email == email,
        NotificationRecord.kind == "approval",
        ApprovalRequest.status == "pending",
    )).scalar() or 0
    return min(MOST, int(unread) + int(pending))
