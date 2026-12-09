"""Guest and link-owner posting over in-memory driven ports."""

import asyncio
from datetime import datetime, timezone

import pytest

from app.business.guest_posting import (
    BudgetCheck, BudgetFull, FullBudget, Guest, GuestLink, GuestPosting, LinkOwnerRoom, LinkReadOnly, NotDelivered,
    SavedReceipt,
)
from tests.unit.shared_facts import MemoryAgents, MemoryRooms, agent_value, room_value
from tests.unit.test_direct_messages import MemoryDirectMessages, MemoryWork

CHECKED_AT = datetime(2026, 12, 10, tzinfo=timezone.utc)


class Work(MemoryWork):
    def write(self):
        pass


class MemoryGuestLinks:
    def __init__(self):
        self.guests = {"session": Guest("maya", "Maya", "guest-maya@guest.invalid", False, True)}

    def guest(self, link, session):
        return self.guests.get(session)


class MemoryGuestBudgets:
    def __init__(self):
        self.full = None
        self.charged = 0

    def available(self, guest, link, limits):
        return BudgetCheck(self.full, CHECKED_AT, CHECKED_AT)

    def charge(self, guest, link, limits, check):
        assert check.guest_at == check.link_at == CHECKED_AT
        self.charged += 1


class RoutingStaging:
    """Routes (records the charges seen at that moment), then runs the parent step, then saves."""

    def __init__(self, messages, budgets):
        self.messages = messages
        self.budgets = budgets
        self.routed = []

    async def stage_message(self, message, prepared=None, *, stage_parent=None, mention_rule=None):
        self.routed.append((message.payload["content"], self.budgets.charged))
        stage_parent()
        return self.messages.append(message)


class Posting:
    def __init__(self):
        self.work = Work()
        self.messages = MemoryDirectMessages(self.work)
        self.budgets = MemoryGuestBudgets()
        self.staging = RoutingStaging(self.messages, self.budgets)
        rooms = MemoryRooms([room_value("jam", agents=("pr-reviewer",))])
        agents = MemoryAgents([agent_value("pr-reviewer", display_name="Claude Code")])
        self.operations = GuestPosting(self.work, MemoryGuestLinks(), self.budgets, None, self.messages,
                                       self.staging, rooms, agents)

    def guest_post(self, content, key=None, *, can_post=True, workspace_token=True):
        link = GuestLink("link", "workspace", "jam", False, True, True, False, "link", (), can_post, "none",
                         workspace_token, True)
        return asyncio.run(self.operations.post_as_guest(link, "session", lambda: None, content, key))

    def owner_post(self, content, key=None, *, workspace_token=True):
        room = LinkOwnerRoom("workspace", "jam", workspace_token, True)
        return asyncio.run(self.operations.post_as_link_owner(room, "Alex", content, key))


@pytest.fixture
def posting():
    return Posting()


@pytest.mark.parametrize(("content", "posted", "can_post"), [
    pytest.param("@claude code hi", "@pr-reviewer hi", True, id="display-name"),
    pytest.param("thanks @Claude Code, and cc me@claude.code", "thanks @pr-reviewer, and cc me@claude.code", True,
                 id="address-left"),
    pytest.param("anyone?", None, False, id="read-only"),
])
def test_guest_post_addresses_the_agent_by_the_name_people_see(posting, content, posted, can_post):
    if not can_post:
        with pytest.raises(LinkReadOnly):
            posting.guest_post(content, can_post=False)
        assert posting.staging.routed == []
        return
    result = posting.guest_post(content)
    assert posting.staging.routed == [(posted, 0)]
    assert posting.work.saved[result.posted.message.id].payload["content"] == posted


@pytest.mark.parametrize("full", [FullBudget.GUEST, FullBudget.LINK])
def test_guest_budget_is_charged_after_routing_and_a_full_budget_never_routes(posting, full):
    first = posting.guest_post("Please review", key="first")
    retry = posting.guest_post("Please review", key="first")
    posting.budgets.full = full
    with pytest.raises(BudgetFull) as refused:
        posting.guest_post("Also review", key="second")

    assert retry == SavedReceipt(posting.work.saved[first.posted.message.id])
    assert refused.value.budget == full
    assert posting.staging.routed == [("Please review", 0)], "routed once, before the charge"
    assert posting.budgets.charged == 1, "a keyed retry is not charged again"
    assert list(posting.work.saved) == [first.posted.message.id]


@pytest.mark.parametrize("workspace_token", [True, False], ids=["token", "no-token-login-required"])
@pytest.mark.parametrize("poster", ["guest", "owner"])
def test_a_keyed_post_echoes_its_key(posting, poster, workspace_token):
    post = posting.guest_post if poster == "guest" else posting.owner_post
    if not workspace_token:
        # Today's event guard: a Workspace with no token that requires login refuses the post (502).
        with pytest.raises(NotDelivered):
            post("hello", key="client-key-123", workspace_token=False)
        assert posting.staging.routed == [] and posting.work.saved == {}
        return
    result = post("hello", key="client-key-123")

    saved = posting.work.saved[result.posted.message.id]
    assert result.current == saved
    assert saved.metadata["client_key"] == "client-key-123"
    if poster == "owner":
        assert saved.metadata["share_owner"] is True and saved.source == "human:owner"
        assert posting.budgets.charged == 0, "the owner has no budget"
