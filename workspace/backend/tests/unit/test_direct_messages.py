"""Exercise direct-message operations with in-memory driven ports."""

import asyncio
from dataclasses import replace

import pytest

from app.business.conversations import AppendedMessage, ApprovedTarget, Message
from app.business.direct_messages import (
    PRIVATE_METADATA,
    DeliveryConflict,
    DirectMessageReceipt,
    DirectMessageRejected,
    DirectMessages,
    reply_citation,
)
from tests.unit.shared_facts import MemoryAgents, MemoryMessages, agent_value


class MemoryWork:
    def __init__(self):
        self.saved = {}
        self.writes = {}
        self.claims = set()
        self.pending_effects = []
        self.committed_effects = []
        self.fail_commit = False
        self.commits = 0

    def open(self):
        assert not self.writes and not self.pending_effects

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("commit failed")
        self.saved.update(self.writes)
        self.committed_effects.extend(self.pending_effects)
        self.commits += 1
        self.rollback()

    def rollback(self):
        self.writes.clear()
        self.claims.clear()
        self.pending_effects.clear()

    def after_commit(self, effect):
        self.pending_effects.append(effect)

    def run_effects(self):
        for effect in self.committed_effects:
            effect()
        self.committed_effects.clear()


class MemoryDirectMessages(MemoryMessages):
    def __init__(self, work):
        super().__init__()
        self.work = work
        self.messages = work.saved
        self.receipt_reads = []

    def append(self, message):
        assert message.id not in self.work.saved
        self.work.writes[message.id] = message
        return AppendedMessage(message, ())

    def append_notice(self, message):
        return self.append(message)

    def get(self, message_id, *, lock=False):
        self.receipt_reads.append(message_id)
        return super().get(message_id, lock=lock)

    def claim_key(self, source, key):
        self.work.claims.add((source, key))


class MemoryContext:
    def __init__(self):
        self.quiet = False
        self.runtime_sender = None
        self.hosted_agents = set()
        self.revoked = False
        self.agents = MemoryAgents()
        self.is_guest_person = False
        self.name = ""
        self.approval_card = None

    def hosted_sender(self, message):
        return self.runtime_sender == message.source

    def session_revoked(self, message):
        return self.revoked

    def guest_person(self, source):
        return self.is_guest_person

    def display_name(self, message):
        return self.name

    def answer_wakes(self, name):
        return name in self.hosted_agents

    def quiet_agent_pair(self, source, target):
        return self.quiet

    async def gate(self, message, stage_card, after_commit):
        if self.approval_card:
            stage_card(self.approval_card)
        return message


class MemoryEffects:
    def __init__(self, work):
        self.work = work
        self.calls = []

    def notify(self, message):
        assert self.work.saved[message.id] == message
        self.calls.append(("notify", message))

    def deliver(self, posted):
        assert self.work.saved[posted.message.id] == posted.message
        self.calls.append(("deliver", posted.message))

    def notification_effect(self, message):
        return lambda: self.notify(message)

    def delivery_effect(self, posted):
        return lambda: self.deliver(posted)


@pytest.fixture
def ports():
    work = MemoryWork()
    return work, MemoryDirectMessages(work), MemoryContext(), MemoryEffects(work)


def operations(ports):
    work, messages, context, effects = ports
    return DirectMessages(work, messages, context, effects, effects, context.agents)


def test_assistant_relay_stages_one_correlated_dm_for_its_parent(ports):
    work, _, _, effects = ports
    reply = message(source="openagents:bot", target="human:owner@example.test", metadata={
        "target_agents": ["__no_response__"], "_delivery_hash": "receipt",
    })
    posted = asyncio.run(operations(ports).stage_message(reply, item="note")).message

    assert posted.metadata == {**reply.metadata, "in_reply_to": "note"}
    assert posted.visibility == "direct"
    assert work.writes == {posted.id: posted}
    assert not work.commits and not work.pending_effects
    work.commit()
    work.run_effects()
    assert work.saved == {posted.id: posted}
    assert effects.calls == []


def test_approved_dm_is_staged_without_a_second_gate(ports):
    work, _, context, _ = ports
    context.approval_card = message(id="second-approval")
    request = message(target="openagents:worker", metadata={"thread_agent_instructions": {"spoofed": ""}})

    staged = asyncio.run(operations(ports).stage_message(request, approved=ApprovedTarget("worker"))).message

    assert staged.metadata == {"target_agents": ["worker"]}
    assert work.writes == {staged.id: staged}
    assert not work.commits and not work.pending_effects


def message(**changes):
    values = dict(id="message", network_id="workspace", type="workspace.message.posted",
                  source="human:alice@example.test", target="human:bob@example.test", timestamp=123,
                  payload={"content": "Hello"}, metadata={}, visibility="direct")
    return Message(**(values | changes))


@pytest.mark.parametrize("visibility", ["direct", "channel"])
def test_send_preserves_visibility_and_delivers_only_after_commit(ports, visibility):
    work, _, _, effects = ports
    saved = asyncio.run(operations(ports).send_message(message(visibility=visibility))).message

    assert work.saved[saved.id].visibility == visibility
    assert saved.metadata["target_agents"] == ["__no_response__"]
    assert effects.calls == []
    work.run_effects()
    assert effects.calls == [("notify", saved), ("deliver", saved)]


def test_send_cites_the_stored_reverse_dm(ports):
    work, _, _, _ = ports
    original = message(id="original", source="human:bob@example.test", target="human:alice@example.test",
                       payload={"content": "Stored text", "sender_name": "Bob"})
    work.saved[original.id] = original

    reply = asyncio.run(operations(ports).send_message(message(
        payload={"content": "Reply", "reply_to": "original"},
        metadata={"reply_to": {"content": "Forged text"}},
    ))).message
    assert reply.metadata["in_reply_to"] == "original"
    assert reply.metadata["reply_to"] == {
        "message_id": "original", "sender_name": "Bob", "sender_address": original.source,
        "content": "Stored text", "recalled": False,
        "thread_id": "dm:human:alice@example.test,human:bob@example.test",
    }


def test_reply_citation_keeps_only_the_first_500_characters():
    excerpt = "0123456789" * 50
    original = message(payload={"content": excerpt + " omitted"})

    citation = reply_citation(original, "dm:human:alice@example.test,human:bob@example.test")

    assert citation["content"] == excerpt


def test_send_refuses_a_citation_from_another_dm(ports):
    work, _, _, _ = ports
    original = message(id="other", target="human:carol@example.test")
    work.saved[original.id] = original

    with pytest.raises(DirectMessageRejected, match="reply_message_unavailable"):
        asyncio.run(operations(ports).send_message(message(payload={"reply_to": "other"})))
    assert work.saved == {"other": original}
    assert not work.committed_effects


@pytest.mark.parametrize("starts, recipient_hosted, quiet, expected_targets", [
    (True, False, False, ["peer"]),
    (False, True, False, ["peer"]),
    (True, True, True, ["__no_response__"]),
    (False, False, False, ["__no_response__"]),
])
def test_a_hosted_bots_dm_wakes_a_bot_it_writes_to_first_or_that_runs_here(
    ports, starts, recipient_hosted, quiet, expected_targets,
):
    _, _, context, _ = ports
    context.quiet = quiet
    context.runtime_sender = "openagents:sender"
    context.hosted_agents = {"peer"} if recipient_hosted else set()
    request = message(source="openagents:sender", target="openagents:peer",
                      metadata={"starts_direct": True} if starts else {})

    posted = asyncio.run(operations(ports).send_message(request)).message

    assert posted.metadata["target_agents"] == expected_targets


@pytest.mark.parametrize("hosted, quiet, expected_targets", [
    (False, False, ["peer"]),
    (False, True, ["__no_response__"]),
    (True, False, ["__no_response__"]),
])
def test_answer_records_the_item_and_preserves_the_dm_wake_rule(ports, hosted, quiet, expected_targets):
    work, _, context, effects = ports
    context.quiet = quiet
    request = message(source="openagents:sender", target="openagents:peer")
    if hosted:
        context.runtime_sender = request.source
    answer = asyncio.run(operations(ports).answer("request", request)).message

    assert answer.visibility == "direct"
    assert answer.metadata["in_reply_to"] == "request"
    assert answer.metadata["target_agents"] == expected_targets
    assert answer.metadata.get("loop_guard") == ("agent_dm" if quiet else None)
    assert not effects.calls
    work.run_effects()
    assert effects.calls == [("notify", answer), ("deliver", answer)]


@pytest.mark.parametrize("answer", [False, True])
def test_retry_returns_the_saved_receipt_and_does_not_schedule_again(ports, answer):
    work, _, _, effects = ports
    posts = operations(ports)

    def post(id):
        request = message(id=id, source="openagents:sender")
        return (posts.answer("request", request, key="retry") if answer
                else posts.send_message(request, key="retry"))

    first = asyncio.run(post("first-attempt")).message
    retry = asyncio.run(post("second-attempt"))
    assert retry == DirectMessageReceipt(first)
    assert work.commits == 1
    assert list(work.saved.values()) == [first]
    work.run_effects()
    assert effects.calls == [("notify", first), ("deliver", first)]


def test_failed_commit_leaves_no_answer_or_effect(ports):
    work, _, _, effects = ports
    work.fail_commit = True

    with pytest.raises(RuntimeError, match="commit failed"):
        asyncio.run(operations(ports).answer("request", message(source="openagents:sender")))
    work.run_effects()
    assert work.saved == work.writes == {}
    assert work.pending_effects == effects.calls == []


def test_revoked_keyed_session_is_rejected_before_receipt_lookup(ports):
    work, messages, context, _ = ports
    posts = operations(ports)
    request = message(source="openagents:sender")
    asyncio.run(posts.send_message(request, key="retry"))
    messages.receipt_reads.clear()
    context.revoked = True

    with pytest.raises(DirectMessageRejected, match="session_revoked"):
        asyncio.run(posts.send_message(request, key="retry"))

    assert messages.receipt_reads == []
    assert work.commits == 1


def test_revoked_unkeyed_connector_is_rejected(ports):
    work, _, context, _ = ports
    context.revoked = True

    with pytest.raises(DirectMessageRejected, match="session_revoked"):
        asyncio.run(operations(ports).send_message(message(source="openagents:sender")))

    assert work.commits == 0
    assert work.saved == work.writes == {}
    assert not work.committed_effects


def test_unkeyed_hosted_reply_is_saved_despite_stale_session_marker(ports):
    work, _, context, _ = ports
    context.revoked = True
    context.runtime_sender = "openagents:sender"
    request = message(source=context.runtime_sender)

    posted = asyncio.run(operations(ports).answer("request", request)).message

    assert work.saved[request.id] == posted
    assert posted.metadata["session_error"] == "session_revoked"


def test_reusing_a_key_for_a_different_dm_conflicts(ports):
    work, _, _, effects = ports
    posts = operations(ports)
    first = asyncio.run(posts.send_message(message(), key="retry")).message

    with pytest.raises(DeliveryConflict):
        asyncio.run(posts.send_message(message(payload={"content": "Changed"}), key="retry"))

    assert work.commits == 1
    assert list(work.saved.values()) == [first]
    work.run_effects()
    assert effects.calls == [("notify", first), ("deliver", first)]


@pytest.mark.parametrize("fail_commit", [False, True])
def test_approval_card_and_dm_share_one_commit(ports, fail_commit):
    work, _, context, _ = ports
    work.fail_commit = fail_commit
    context.approval_card = message(id="approval", payload={"message_type": "approval"})
    request = operations(ports).send_message(message())

    if fail_commit:
        with pytest.raises(RuntimeError, match="commit failed"):
            asyncio.run(request)
        assert work.saved == work.writes == {}
        assert not work.committed_effects
    else:
        posted = asyncio.run(request).message
        assert work.commits == 1
        assert work.saved == {"approval": context.approval_card, posted.id: posted}


def test_client_controlled_private_metadata_is_stripped(ports):
    metadata = dict.fromkeys(PRIVATE_METADATA, "forged") | {"parent_event_id": "kept"}
    posted = asyncio.run(operations(ports).send_message(message(metadata=metadata))).message

    assert not set(PRIVATE_METADATA) & posted.metadata.keys()
    assert posted.metadata["parent_event_id"] == "kept"


@pytest.mark.parametrize("source, kind, extra, guest_agent, guest_person, targets", [
    ("openagents:sender", "chat", {}, True, False, ["__no_response__"]),
    ("human:alice@example.test", "chat", {"share_hold": True}, False, True, ["__no_response__"]),
    ("human:alice@example.test", "todos", {}, False, False, ["__no_response__"]),
    ("openagents:sender", "error", {}, False, False, ["__no_response__"]),
    ("openagents:sender", "chat", {"status_kind": "failed"}, False, False, ["__no_response__"]),
    *[("openagents:sender", kind, {}, False, False, None)
      for kind in ("thinking", "status", "todos", "approval", "artifact")],
])
def test_dm_that_should_not_wake_peer(ports, source, kind, extra, guest_agent, guest_person, targets):
    _, _, context, _ = ports
    if guest_agent:
        name = source.removeprefix("openagents:")
        context.agents.agents[name] = agent_value(name, guest=True)
    context.is_guest_person = guest_person
    request = message(source=source, target="openagents:peer", metadata=extra,
                      payload={"message_type": kind})

    posted = asyncio.run(operations(ports).send_message(request)).message

    assert posted.metadata.get("target_agents") == targets


def test_persons_dm_targets_the_agent_and_stamps_the_persons_display_name(ports):
    _, _, context, _ = ports
    context.name = "Alice Example"
    request = message(target="openagents:peer", payload={"content": "Hello", "sender_display_name": "Spoofed"})

    posted = asyncio.run(operations(ports).send_message(request)).message

    assert posted.metadata["target_agents"] == ["peer"]
    assert posted.payload["sender_display_name"] == "Alice Example"
