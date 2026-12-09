from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from app.business.room_recipient_selection import Assign, RoutingClient, RoutingDisposition
from tests.unit.test_room_recipient_selection import routing  # noqa: F401


def _create_thread(routing, *, name, by, director=None):
    routing.only_alpha()
    email = f"{by}@acme.test" if by else None
    routing.room_name = name
    routing.reads.people_in_room = {person for person in (email, director) if person}
    routing.facts.channel = replace(routing.facts.channel, director_email=director or email, master_agent=None)
    return name


def _post(routing, *, channel, by, content, source=None, email=True):
    assert routing.room_name == channel
    routing.facts.person = replace(routing.facts.person, email=f"{by}@acme.test" if email else None)
    routing.latest_post = routing.post(content, source=source or f"human:{by}")
    return routing.latest_post.message.metadata


@pytest.fixture
def router(routing):
    facts = routing.reads
    facts.routing_enabled = lambda: True
    facts.recent_turns = lambda room, before: ()
    facts.collaboration = lambda room: Mock(for_agent=Mock(return_value=None))
    model = routing.selection.model
    model.client.return_value = RoutingClient.GENERAL
    calls = []

    def install(result, decision):
        async def decide(client, question):
            calls.append({"allowed": [name for name, _ in question.participants],
                          "allow_human_stop": question.human_stop})
            return Assign(result[0]) if result else RoutingDisposition(decision)

        model.decide = AsyncMock(side_effect=decide)
        return calls

    return install


class TestDirectorRule:
    def test_non_director_without_mention_is_information(self, routing):
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="FYI the staging DB was rotated")
        assert meta.get("informational") is True
        assert meta.get("director_email") == "mia@acme.test"
        assert meta.get("target_agents") == ["__no_response__"]
        assert "staging DB" in routing.latest_post.message.payload["content"]
        assert not routing.latest_post.changes.notices

    def test_non_director_with_mention_routes_but_is_flagged(self, routing):
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="@agent-alpha can you re-run the eval?")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert meta.get("from_non_director") is True
        assert meta.get("director_email") == "mia@acme.test"
        assert not meta.get("informational")

    def test_director_is_routed_as_before(self, routing):
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="mia", content="please start the eval")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational") and not meta.get("from_non_director")

    def test_director_email_is_case_insensitive(self, routing):
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="Mia", content="go ahead")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational")

    def test_thread_without_director_is_unchanged(self, routing):
        # Created by an agent → no director; anyone's plain message routes.
        ch = _create_thread(routing, name="open-floor", by=None)
        meta = _post(routing, channel=ch, by="ned", content="status?")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational") and not meta.get("from_non_director")
        assert "director_email" not in meta

    def test_unidentified_sender_is_not_treated_as_non_director(self, routing):
        # Legacy token-only clients post as human:<name> without an email —
        # never silence them.
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="someone", content="hello", email=False)
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational")

    def test_task_thread_is_exempt(self, routing):
        ch = _create_thread(routing, name="task:abc123", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="unblocked — creds are in the vault")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational") and not meta.get("from_non_director")

    def test_agent_messages_are_not_affected(self, routing):
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="x", content="Done — results attached.",
                     source="openagents:agent-alpha", email=False)
        assert not meta.get("informational") and not meta.get("from_non_director")


class TestNonDirectorRouting:
    """A non-director's plain message reaches an agent only when the router names one."""

    def test_the_rooms_explicit_director_can_assign_work(self, routing, router):
        # Creator and director are two people in the room, so the director's
        # plain message is the router's to place.
        router([], decision="stop")
        ch = _create_thread(routing, name="handed", by="ned", director="mia@acme.test")
        meta = _post(routing, channel=ch, by="ned", content="notes from the call")
        assert meta.get("informational") is True
        assert meta.get("director_email") == "mia@acme.test"
        router(["agent-alpha"], decision="assign")
        meta = _post(routing, channel=ch, by="mia", content="kick it off")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("informational") and not meta.get("from_non_director")

    def test_answer_to_the_agent_reaches_it_flagged(self, routing, router):
        calls = router(["agent-alpha"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="yes, go ahead and save it")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert meta.get("from_non_director") is True
        assert meta.get("director_email") == "mia@acme.test"
        assert not meta.get("informational")
        assert calls == [{"allowed": ["agent-alpha"], "allow_human_stop": True}]

    def test_passive_thread_never_routes_a_plain_message(self, routing, router):
        calls = router(["agent-alpha"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        routing.mode = "passive"
        meta = _post(routing, channel=ch, by="ned", content="the alignment is off, redo the layout")
        assert meta.get("informational") is True
        assert meta.get("target_agents") == ["__no_response__"]
        assert calls == []  # no router call at all

    def test_passive_thread_still_delivers_mentions(self, routing, router):
        calls = router(["agent-alpha"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        routing.mode = "passive"
        meta = _post(routing, channel=ch, by="ned", content="@agent-alpha redo the layout")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert meta.get("from_non_director") is True
        assert calls == []

    def test_message_to_a_person_is_not_routed(self, routing, router):
        calls = router(["agent-alpha"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="@mia@acme.test can you fix the ripple issue?")
        assert meta.get("informational") is True
        assert calls == []

    @pytest.mark.parametrize("decision", ["stop", "ask"])
    def test_router_without_recipient_keeps_information(self, routing, router, decision):
        router([], decision=decision)
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="FYI the staging DB was rotated")
        assert meta.get("informational") is True
        assert meta.get("target_agents") == ["__no_response__"]
        # No chooser card or routing decision is shown for a non-director's note.
        assert "routing_choice" not in meta and "routing_decision" not in meta

    def test_router_cannot_wake_a_non_participant(self, routing, router):
        router(["agent-beta"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="ned", content="can someone check this?")
        assert meta.get("informational") is True
        assert meta.get("target_agents") == ["__no_response__"]

    def test_director_messages_are_not_flagged(self, routing, router):
        router(["agent-alpha"], decision="assign")
        ch = _create_thread(routing, name="launch", by="mia")
        meta = _post(routing, channel=ch, by="mia", content="please start the eval")
        assert meta.get("target_agents") == ["agent-alpha"]
        assert not meta.get("from_non_director") and not meta.get("informational")
