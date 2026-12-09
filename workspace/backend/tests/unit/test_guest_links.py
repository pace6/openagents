"""Shared conversation reads and link settings over memory ports."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.business.conversations import GuestHistory, Message, Page, RoomHistory
from app.business.guest_links import (
    GuestLinkDescriptionFacts, GuestLinkReads, GuestLinkSettings, LinkError, LinkInvitationFacts, SavedGuestLink,
    public_message,
)
from app.business.guest_posting import Guest, GuestLink, GuestPosting, InviteSignInRequired, NotInvited

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


class LinkReads:
    def __init__(self, *, invited=False):
        self.link = GuestLink(
            "link", "workspace", "jam", False, True, True, False, "invited" if invited else "link",
            ("maya@acme.test",) if invited else (), True, "none", True, False,
        )
        self.windows = {}
        posting = GuestPosting(None, self, None, None, None, None, None, None)
        self.reads = GuestLinkReads(posting.open_link, self, self, self.read_room)

    def live(self, token):
        return self.link if token == "token" else None

    def owns(self, link, person):
        return False

    def guest(self, link, session):
        return None

    def invited_guest(self, link, person):
        return Guest("maya", "maya", "guest-maya@guest.invalid", False, False, person)

    def describe_facts(self, link, guest):
        return GuestLinkDescriptionFacts("Jam", "Jam Workspace", True, "Alex", None, True, (), frozenset(), None)

    def read_room(self, workspace, request: RoomHistory):
        assert workspace == self.link.workspace
        assert request.room == self.link.room
        return Page(self.windows[request.window])


@pytest.mark.parametrize(("email", "refusal"), [
    pytest.param(None, InviteSignInRequired, id="anonymous"),
    pytest.param("eve@acme.test", NotInvited, id="not-invited"),
    pytest.param("maya@acme.test", None, id="invited"),
])
def test_guest_description_needs_an_invited_sign_in(email, refusal):
    links = LinkReads(invited=True)
    if refusal:
        with pytest.raises(refusal):
            links.reads.describe("token", lambda: email, None)
    else:
        description = links.reads.describe("token", lambda: email, None)
        assert description.link.access == "invited"


def message(id, *, seeded=False):
    return Message(
        id, "workspace", "workspace.message.posted", "human:guest-maya@guest.invalid", "channel/jam", 0,
        {"content": id, "sender_email": "guest-maya@guest.invalid"}, {"share_seed": True} if seeded else {}, "channel",
    )


def test_guest_messages_after_return_only_later_public_messages():
    links = LinkReads()
    anonymous = lambda: None
    links.windows = {
        GuestHistory(101, "seed", None): [message("one"), message("two")],
        GuestHistory(101, "two", None): [],
    }

    page = links.reads.messages("token", anonymous, None, "seed", 100)

    assert [item.payload["content"] for item in page.messages] == ["one", "two"]
    assert links.reads.messages("token", anonymous, None, page.messages[-1].id, 100).messages == []
    for item in page.messages:
        public = public_message(item)
        assert "_delivery_hash" not in public.metadata and "sender_email" not in public.payload


def test_guest_messages_page_backwards_to_the_shared_excerpts():
    links = LinkReads()
    anonymous = lambda: None
    links.windows = {
        GuestHistory(4, None, None): [message(id) for id in ("m4", "m3", "m2", "m1")],
        GuestHistory(4, None, "m2"): [message("m1"), message("m0"), message("seed2", seeded=True),
                                     message("seed1", seeded=True)],
        GuestHistory(11, None, "seed2"): [message("seed1", seeded=True)],
    }

    latest = links.reads.messages("token", anonymous, None, None, 3)
    assert [item.payload["content"] for item in latest.messages] == ["m2", "m3", "m4"]
    assert latest.has_more is True
    older = links.reads.messages("token", anonymous, latest.messages[0].id, None, 3)
    assert [item.payload["content"] for item in older.messages][-2:] == ["m0", "m1"]
    assert older.has_more is True
    oldest = links.reads.messages("token", anonymous, older.messages[0].id, None, 10)
    assert oldest.has_more is False
    assert all(item.metadata.get("share_seed") for item in oldest.messages)


def test_guest_messages_refuse_both_cursors():
    links = LinkReads()
    with pytest.raises(LinkError) as refusal:
        links.reads.messages("token", lambda: None, "y", "x", 100)
    assert refusal.value.status == 400


class MemoryLinkSettings:
    def __init__(self):
        self.row = SavedGuestLink(
            "link", "jam", "token", True, "none", "invited", True, ("maya@acme.test",), None, None, NOW,
        )
        self.staged = self.row
        self.settings = GuestLinkSettings(self, self, self, lambda: NOW)

    def owned(self, workspace, link):
        assert (workspace, link) == ("workspace", self.row.id)
        return LinkInvitationFacts(self.row.token, "Alex", self.row.access, self.row.invited_emails)

    def save(self, link, field, value):
        assert link == self.row.id
        if field == "invited_emails":
            value = tuple(value)
        self.staged = replace(self.staged, **{field: value})
        return lambda: self.row

    def invite_title(self, workspace, link):
        assert (workspace, link) == ("workspace", self.row.id)
        return "Jam"

    def revoke_invited_guest(self, link, email):
        pass

    def send(self, token, title, inviter, emails):
        pass

    def open(self):
        self.staged = self.row

    def write(self):
        pass

    def commit(self):
        self.row = self.staged


@pytest.mark.parametrize(("changes", "refusal"), [
    pytest.param([{"access": "link"}, {"access": "invited"}], None, id="access"),
    pytest.param([{"approval_mode": "off"}, {"approval_mode": "none"}, {"approval_mode": "owner"}], None, id="approval"),
    pytest.param([{"can_post": False}], None, id="posting"),
    pytest.param([{"approval_mode": "sometimes"}], 400, id="invalid-approval"),
])
def test_guest_link_updates_the_supplied_setting(changes, refusal):
    link = MemoryLinkSettings()
    for patch in changes:
        expiry = NOW + timedelta(days=7) if patch.get("approval_mode") == "owner" else None
        if expiry is not None:
            link.row = replace(link.row, expires_at=expiry)
        if refusal:
            with pytest.raises(LinkError) as refused:
                link.settings.update("workspace", "link", patch)
            assert refused.value.status == refusal
            continue
        saved = link.settings.update("workspace", "link", patch)
        assert all(getattr(saved, field) == value for field, value in patch.items())
        if "can_post" in patch:
            assert saved.approval_mode == "none"
        if expiry is not None:
            assert saved.expires_at == expiry


def test_guest_invite_reports_only_new_addresses():
    link = MemoryLinkSettings()
    _, added = link.settings.invite(None, "workspace", "link", ["eve@acme.test", "maya@acme.test"])
    assert added == ["eve@acme.test"]


def test_guest_invite_refuses_an_invalid_address():
    link = MemoryLinkSettings()
    with pytest.raises(LinkError) as refusal:
        link.settings.invite(None, "workspace", "link", ["eve@acme.test", "maya@acme.test", "bad"])
    assert refusal.value.status == 400


def test_guest_uninvite_leaves_only_other_invitees():
    link = MemoryLinkSettings()
    link.row = replace(link.row, invited_emails=("maya@acme.test", "eve@acme.test"))

    link.settings.uninvite("workspace", "link", "maya@acme.test")

    invites = link.settings.invites("workspace", "link")
    assert (invites.access, invites.emails) == ("invited", ("eve@acme.test",))
