"""Guest request and keeper-notice rules over in-memory ports."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.business.access import allows_workspace
from app.business.conversations import AppendedMessage, Message
from app.business.guest_links import LinkError
from app.business.guest_posting import GuestLink
from app.business.guest_requests import (
    GuestRequestDecisions, GuestRequestDetails, HeldGuestRequest, guest_request_notice,
)
from app.business.notifications import NotificationStager
from app.routers import guest_links as routes
from app.services import workspace_directory
from tests.fakes.access import MemoryWorkspaceCredentials
from tests.fakes.notifications import MemoryInbox
from tests.unit.test_guest_posting import Posting

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
CONTENT = "@pr-reviewer review with @proofreader"
SOURCE = "human:guest-maya@guest.invalid"


class MemoryRequests:
    def __init__(self):
        self.request = HeldGuestRequest("request", "workspace", "jam", "maya", "held", "pending", NOW, None)
        self.original = Message(
            "held", "workspace", "workspace.message.posted", SOURCE, "channel/jam", 1,
            {"content": CONTENT}, {"guest": {"id": "maya", "name": "Maya"}, "share_hold": "request",
                                   "share_request": {"id": "request", "status": "pending"}}, "channel",
        )
        self.commits = []
        self.added = []
        self.operations = GuestRequestDecisions(self, self, lambda: NOW)

    def add(self, request):
        self.added.append(request)

    def pending(self, workspace, room):
        row = self.request
        return [row] if (row.workspace, row.room, row.status) == (workspace, room, "pending") else []

    def lock(self, request):
        return self.request if request == self.request.id else None

    def details(self, workspace, request):
        return GuestRequestDetails("Maya", self.original)

    def save_decision(self, request, decider):
        self.changes.append((request.status, decider))
        self.request = request

    def save_release(self, request, message_id):
        self.changes.append((request, message_id))

    def stage(self, message, notice):
        self.changes.append(message)
        return None if notice is not None else AppendedMessage(message, ())

    def open(self):
        self.changes = []

    def write(self):
        pass

    def commit(self):
        self.commits.append(tuple(self.changes))

    def decide(self, decision, decider="human:alex@acme.test"):
        return self.operations.decide("workspace", "jam", "request", decision, decider, "Alex", self.stage)


def test_pending_guest_requests_show_the_named_guest():
    requests = MemoryRequests()

    waiting, = requests.operations.pending("workspace", "jam")

    assert waiting.guest_name == "Maya"


def test_full_workspace_refuses_an_outsider_its_guest_request_list(monkeypatch):
    workspace = SimpleNamespace(id="workspace")
    monkeypatch.setattr(routes, "_resolve_workspace", lambda db, network: workspace)

    def access(target, token, authorization, db, *, min_role):
        assert target is workspace and authorization == "Bearer eve" and min_role == "admin"
        return allows_workspace(
            MemoryWorkspaceCredentials(authoritative_bearer=True, token_matches=False, role=None),
            minimum_role=min_role,
        )

    monkeypatch.setattr(routes, "verify_workspace_access", access)
    response = routes.workspace_requests("workspace", "jam", None, None, "Bearer eve")
    assert response.status_code == 403


def test_a_public_guest_token_cannot_approve_the_owners_request(monkeypatch):
    workspace = SimpleNamespace(settings={"openagents_share": {}}, password_hash="owner-token")
    monkeypatch.setattr(workspace_directory, "resolve_workspace", lambda db, network: workspace)

    response = routes.owner_room_decide(
        "workspace", "request", routes.RequestDecision(decision="approve"), None,
        None, "public-guest-token", None,
    )

    assert response.status_code == 404


def test_approving_a_guest_request_releases_the_original_once():
    requests = MemoryRequests()

    result = requests.decide("approve")

    assert result.view().request.status == "approved"
    assert requests.operations.pending("workspace", "jam") == []
    decision, message, receipt = requests.commits
    assert decision[0] == ("approved", "human:alex@acme.test")
    assert decision[1].payload["content"] == "Alex approved Maya's request."
    release, = message
    assert release.payload["content"] == CONTENT
    assert release.source == SOURCE and release.metadata["share_released_from"] == "held"
    assert receipt == (("request", release.id),)
    assert result.release.message == release

    with pytest.raises(LinkError) as refused:
        requests.decide("decline")
    assert refused.value.status == 409


def test_declining_a_guest_request_records_a_notice_without_releasing_it():
    requests = MemoryRequests()

    result = requests.decide("decline", "owner")

    assert result.view().request.status == "declined"
    assert result.release is None
    decision, = requests.commits
    assert "declined" in decision[1].payload["content"]
    assert decision[1].metadata["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize(("text", "held"), [
    pytest.param("just a comment", False, id="comment"),
    pytest.param(CONTENT, True, id="addressed"),
])
def test_guest_post_holds_only_an_addressed_request_in_owner_mode(text, held):
    posting = Posting()
    requests = MemoryRequests()
    posting.operations.requests = requests
    link = GuestLink("link", "workspace", "jam", False, True, True, False, "link", (), True, "owner", True, True)

    saved = asyncio.run(posting.operations.post_as_guest(link, "session", lambda: None, text, None)).posted.message

    assert ("share_request" in saved.metadata) is held
    if held:
        assert saved.metadata["share_request"]["status"] == "pending"


def test_keeper_notice_uses_its_saved_id_and_the_keeper_recipient():
    inbox = MemoryInbox()
    stager = NotificationStager(inbox, inbox)
    draft = guest_request_notice("notice-owner@issue.test", "jam", "Maya", "@pr-reviewer Review the report")

    inbox.open()
    row = stager.notify("workspace", draft)
    inbox.write()
    inbox.commit()

    assert row.title == "Maya is waiting for your approval"
    notice, = inbox.effects
    assert (notice.id, notice.workspace_id, notice.channel_name, notice.reason) == (row.id, "workspace", "jam", "share_request")
    assert (notice.recipient_email, notice.source, notice.action_ref) == ("notice-owner@issue.test", "system:share", "")
    assert row.action_ref is None
