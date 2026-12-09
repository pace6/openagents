"""Desktop sender identity: which email a client's post is from."""

import pytest

from app.services.message_identity import human_sender_email


@pytest.mark.parametrize(
    "payload, metadata",
    [
        ({"sender_id": "Owner@Example.com"}, {}),
        ({}, {"sender_email": "Owner@Example.com"}),
        ({"sender_email": "Owner@Example.com"}, {}),
    ],
)
def test_desktop_sender_identity(payload, metadata):
    assert human_sender_email(payload, metadata) == "owner@example.com"


def test_non_email_sender_id_is_anonymous():
    assert human_sender_email({"sender_id": "profile-123"}) is None
