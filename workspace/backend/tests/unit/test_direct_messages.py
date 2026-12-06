"""Exercise direct-message operations with in-memory driven ports."""

import asyncio
from dataclasses import replace

import pytest

from app.business.conversations import AppendedMessage, Message
from app.business.direct_messages import DirectMessageRejected, DirectMessages


class MemoryWork:
    def __init__(self):
        self.saved = {}
        self.writes = {}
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
        self.pending_effects.clear()

    def after_commit(self, effect):
        self.pending_effects.append(effect)

    def run_effects(self):
        for effect in self.committed_effects:
            effect()
        self.committed_effects.clear()


class MemoryMessages:
    def __init__(self, work):
        self.work = work

    def append(self, message):
        assert message.id not in self.work.saved
        self.work.writes[message.id] = message
        return AppendedMessage(message, ())

    def get(self, message_id):
        return self.work.saved.get(message_id)

    def receipt(self, message, key, *, claim):
        identity = f"{message.network_id}/{message.source}/{key}"
        return replace(message, id=identity), self.get(identity)


class MemoryContext:
    def __init__(self):
        self.quiet = False

    def session_revoked(self, message):
        return False

    def guest_agent(self, source):
        return False

    def guest_person(self, source):
        return False

    def display_name(self, message):
        return ""

    def quiet_agent_pair(self, source, target):
        return self.quiet

    async def gate(self, message, stage_card):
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


@pytest.fixture
def ports():
    work = MemoryWork()
    return work, MemoryMessages(work), MemoryContext(), MemoryEffects(work)


def operations(ports, *, hosted=False):
    work, messages, context, effects = ports
    return DirectMessages(work, messages, context, effects, effects, hosted=hosted)


def message(**changes):
    values = dict(id="message", network_id="workspace", type="workspace.message.posted",
                  source="human:alice@example.test", target="human:bob@example.test", timestamp=123,
                  payload={"content": "Hello"}, metadata={}, visibility="direct")
    return Message(**(values | changes))


@pytest.mark.parametrize("visibility", ["direct", "channel"])
def test_send_preserves_visibility_and_delivers_only_after_commit(ports, visibility):
    work, _, _, effects = ports
    saved = asyncio.run(operations(ports).send_message(message(visibility=visibility)))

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
    )))
    assert reply.metadata["in_reply_to"] == "original"
    assert reply.metadata["reply_to"] == {
        "message_id": "original", "sender_name": "Bob", "sender_address": original.source,
        "content": "Stored text", "recalled": False,
        "thread_id": "dm:human:alice@example.test,human:bob@example.test",
    }


def test_send_refuses_a_citation_from_another_dm(ports):
    work, _, _, _ = ports
    original = message(id="other", target="human:carol@example.test")
    work.saved[original.id] = original

    with pytest.raises(DirectMessageRejected, match="reply_message_unavailable"):
        asyncio.run(operations(ports).send_message(message(payload={"reply_to": "other"})))
    assert work.saved == {"other": original}
    assert not work.committed_effects


@pytest.mark.parametrize("hosted, quiet, expected_targets", [
    (False, False, ["peer"]),
    (False, True, ["__no_response__"]),
    (True, False, ["__no_response__"]),
])
def test_answer_records_the_item_and_preserves_the_dm_wake_rule(ports, hosted, quiet, expected_targets):
    work, _, context, effects = ports
    context.quiet = quiet
    answer = asyncio.run(operations(ports, hosted=hosted).answer(
        "request", message(source="openagents:sender", target="openagents:peer"),
    ))

    assert answer.visibility == "direct"
    assert answer.metadata["in_reply_to"] == "request"
    assert answer.metadata["target_agents"] == expected_targets
    assert answer.metadata.get("loop_guard") == ("agent_dm" if quiet else None)
    assert not effects.calls
    work.run_effects()
    expected = [("notify", answer), ("deliver", answer)] if hosted else [("deliver", answer)]
    assert effects.calls == expected


@pytest.mark.parametrize("answer", [False, True])
def test_retry_returns_the_saved_receipt_and_does_not_schedule_again(ports, answer):
    work, _, _, effects = ports
    posts = operations(ports)

    def post(id):
        request = message(id=id, source="openagents:sender")
        return (posts.answer("request", request, key="retry") if answer
                else posts.send_message(request, key="retry"))

    first = asyncio.run(post("first-attempt"))
    retry = asyncio.run(post("second-attempt"))
    assert retry == first
    assert work.commits == 1
    assert list(work.saved.values()) == [first]
    work.run_effects()
    assert effects.calls == [("deliver", first)]


def test_failed_commit_leaves_no_answer_or_effect(ports):
    work, _, _, effects = ports
    work.fail_commit = True

    with pytest.raises(RuntimeError, match="commit failed"):
        asyncio.run(operations(ports).answer("request", message(source="openagents:sender")))
    work.run_effects()
    assert work.saved == work.writes == {}
    assert work.pending_effects == effects.calls == []
