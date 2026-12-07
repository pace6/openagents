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

from functools import partial

from app.business.notifications import badge_count
from app.services.approvals import badge_pending
from app.services.notify import badge_unread


def badge_for(db, email: str) -> int:
    return badge_count(email, partial(badge_unread, db), partial(badge_pending, db))
