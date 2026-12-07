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

from app.infrastructure.postgres.notifications import badge_for_session


def badge_for(db, email: str) -> int:
    return badge_for_session(db, email)
