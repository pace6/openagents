"""Bot tool decisions at the owning Business Logic ports."""

from dataclasses import replace

import pytest

from app.business.bot_posts import (
    BotAnswerTarget, BotFreeContext, BotPosts, BotPostReceipt, BotPostRefused, DirectOutcome,
)
from app.business.bot_room_reads import BotRoomReads
from app.business.bot_tools import (
    AmbiguousPeerName, BotChoiceRefused, BotPeer, BotRoomName, BotToolAccess, BotToolActor, ConnectorAccess, ConnectorBotMembership,
    RunBotMembership, bot_tool_mention_targets, calls_all_bots, choose_owned_bot, choose_peer,
    choose_posting_room, UnknownPeer,
)
from app.business.conversations import LatestHistory, Message, Page, RoomHistory
from app.business.reactions import ReactionChange, plan_reaction, wakes_reaction_author
from app.business.room_names import ASSISTANT_ROOM_PREFIX
from tests.fakes.files import MemoryWork


class MemoryBotIdentity:
    def __init__(self):
        self.runs = {}
        self.members = {}
        self.tokens = {}

    def run_membership(self, configuration_id):
        return self.runs.get(configuration_id)

    def connector_membership(self, workspace_id, agent_name):
        return self.members.get((workspace_id, agent_name))

    def node_for_token(self, workspace_id, token):
        return self.tokens.get((workspace_id, token))

from tests.unit.shared_facts import MemoryMessages, MemoryRooms, room_value


def test_run_access_refuses_a_bot_removed_since_its_reference_was_issued():
    facts = MemoryBotIdentity()
    bot = BotToolActor("run-bot", "team", "grok", "owner@example.test")
    facts.runs[bot.id] = RunBotMembership(bot, "offline")
    access = BotToolAccess(MemoryWork([]), facts)

    assert access.resolve_run_bot(bot.id) == bot
    facts.runs[bot.id] = replace(facts.runs[bot.id], status="removed")
    assert access.resolve_run_bot(bot.id) is None


def test_connector_access_checks_the_tokens_device_when_the_agent_exists():
    facts = MemoryBotIdentity()
    facts.members["team", "grok"] = ConnectorBotMembership("online", "device-a")
    facts.tokens.update({("team", "a-token"): "device-a", ("team", "b-token"): "device-b"})
    access = BotToolAccess(MemoryWork([]), facts)

    assert access.connector_access("team", "grok", "a-token") is ConnectorAccess.ALLOWED
    assert access.connector_access("team", "grok", "b-token") is ConnectorAccess.DIFFERENT_NODE
    assert access.connector_access("team", "grok", "workspace-token") is ConnectorAccess.ALLOWED
    assert access.connector_access("team", "ghost", "workspace-token") is ConnectorAccess.MISSING_BOT


@pytest.mark.parametrize(("text", "group", "targets"), [
    ("@bots please check", True, ["golf", "kokkok"]),
    ("@บอททุกตัว please check", True, ["golf", "kokkok"]),
    ("`@bots` in code is not a call", False, []),
    ("The report is ready. @golf please check", False, ["golf"]),
])
def test_bot_tool_targets_keep_the_provider_mention_grammar(text, group, targets):
    assert calls_all_bots(text) is group
    assert bot_tool_mention_targets(("dot", "golf", "__no_response__", "kokkok"), "dot", text) == targets


def test_free_post_selects_a_joined_room_by_title():
    room = BotRoomName("general", "Bug Report")
    assert choose_posting_room([room], "#bug report") == room


def test_free_post_with_more_than_one_owned_bot_needs_a_matching_name():
    names = ["dot", "golf"]
    assert choose_owned_bot(names, "") is BotChoiceRefused.NAME_REQUIRED
    assert choose_owned_bot(names, "golf") == "golf"
    assert choose_owned_bot(names, "someone") is BotChoiceRefused.UNKNOWN_NAME


def test_only_adding_a_new_reaction_to_a_bot_answer_schedules_a_wake():
    assert plan_reaction(True, False) is ReactionChange.ADD
    assert plan_reaction(True, True) is ReactionChange.KEEP
    assert plan_reaction(False, True) is ReactionChange.REMOVE
    assert wakes_reaction_author("openagents:nok")
    assert not wakes_reaction_author("human:mia@acme.test")


BOT = BotToolActor("dot-config", "team", "dot", "owner@example.test")
SALES = room_value("sales", title="Sales", id="sales-id", agents=(BOT.agent_name, "golf", "another"))


def message(key, *, room="sales", source="human:mia@example.test", timestamp=123):
    return Message(key, BOT.workspace_id, "workspace.message.posted", source, f"channel/{room}",
                   timestamp, {"content": key}, {}, "channel")


MIA = BotPeer("u-1", "Mia", "human:mia@example.test")
OTHER_MIA = BotPeer("u-2", "Mia", "human:mia2@example.test")
SOM = BotPeer("u-3", "Som", "human:som@example.test")
GOLF = BotPeer("golf", "Golf", "openagents:golf", True)
PEERS = (MIA, OTHER_MIA, SOM, GOLF)


class MemoryBotPosting:
    def __init__(self, effects):
        self.effects = effects
        self.receipts = []
        self.messages = MemoryMessages()
        self.note_messages = {}
        self.assistant_notes = {}
        self.used_keys = set()
        self.refusal = None
        self.outcome = None
        self.since = 0
        self.held = frozenset()

    def joined_rooms(self, bot):
        return (SALES,) if bot == BOT else ()

    def people(self, bot):
        return PEERS if bot == BOT else ()

    def named_since(self, bot):
        return self.since

    def held_messages(self, bot, other):
        return self.held

    def members(self, room):
        return (BOT.agent_name, "golf", "another") if room == SALES else ()

    def assistant_note_message(self, bot, message_id):
        return self.note_messages.get((bot.workspace_id, message_id))

    def assistant_note(self, bot, room):
        return self.assistant_notes.get((bot.workspace_id, room))

    def used_key(self, bot, target, key, since, limit):
        return (bot.agent_name, target, key, since, limit) in self.used_keys

    def post_attachments(self, agent, owner, files, room, reader_address):
        return []

    def touch(self, bot):
        self.effects.append(("contact", bot))

    async def post(self, delivery, *, reply):
        if self.refusal is not None:
            raise self.refusal
        self.receipts.append((delivery, reply))
        self.effects.append("deliver")
        return self.outcome


@pytest.fixture
def posting():
    effects = []
    ports = MemoryBotPosting(effects)
    now = 90_000_000
    return BotPosts(MemoryWork(effects), ports, ports, ports, ports, lambda: now,
                    MemoryRooms((SALES,)), ports.messages), ports, effects, now


def test_free_context_refuses_an_unjoined_room_before_touching_contact(posting):
    posts, ports, effects, _ = posting

    assert posts.free_context(BOT, "Board", "", needs_room=True) == BotPostReceipt(
        "You are not in a room called Board. Your rooms: #Sales (sales).", True,
    )
    assert ports.receipts == []
    assert effects == ["commit"]


def test_free_context_opens_the_bots_own_assistant_note_by_room_or_message(posting):
    posts, ports, effects, _ = posting
    room = ASSISTANT_ROOM_PREFIX + "note"
    owner = "mia@example.test"
    note = message("note", room=room, source=f"human:{owner}")
    ports.assistant_notes[BOT.workspace_id, room] = (BOT.agent_name, owner)
    ports.note_messages[BOT.workspace_id, note.id] = note

    assert posts.free_context(BOT, room, "", needs_room=True) == BotFreeContext(note.target, f"human:{owner}")
    assert posts.free_context(BOT, "", note.id, needs_room=True) == BotFreeContext(note.target, f"human:{owner}", note)
    assert effects == [("contact", BOT), "commit", ("contact", BOT), "commit"]


def test_free_context_refuses_another_bots_assistant_note_by_room_or_message(posting):
    posts, ports, effects, _ = posting
    room = ASSISTANT_ROOM_PREFIX + "note"
    note = message("note", room=room)
    ports.assistant_notes[BOT.workspace_id, room] = (BOT.agent_name, "mia@example.test")
    ports.note_messages[BOT.workspace_id, note.id] = note
    other = replace(BOT, id="other", agent_name="other")

    assert posts.free_context(other, room, "", needs_room=True) == BotPostReceipt("Room no longer exists.", True)
    assert posts.free_context(other, "", note.id, needs_room=True) == BotPostReceipt(
        "No message with that id in a room you are in or in your direct messages.", True,
    )
    assert effects == ["commit", "commit"]


@pytest.mark.asyncio
async def test_reply_returns_the_runtime_refusal(posting):
    posts, ports, _, _ = posting
    ports.refusal = BotPostRefused("target must be a room (channel/…), a person (human:…) or a bot (openagents:…)")
    target = BotAnswerTarget("openagents:dot", "core", "wake", 0)

    assert await posts.reply(BOT, target, "A reply.", None) == BotPostReceipt(str(ports.refusal), True)
    assert ports.receipts == []


@pytest.mark.asyncio
async def test_free_post_retry_keeps_the_original_and_does_not_touch_contact(posting):
    posts, ports, effects, now = posting
    ports.used_keys.add(("dot", "channel/sales", "same", now - 86_400_000, 500))

    assert await posts.post(BOT, "#sales", "Changed", None, "same", None) == BotPostReceipt(
        "Already posted in #Sales (sales) with this key; not posted again.",
    )
    assert ports.receipts == []
    assert effects == ["commit"]

    for _ in range(2):
        assert await posts.post(BOT, "sales", "New", None, "", None) == BotPostReceipt("Posted in #Sales (sales).")
    assert [(entry.content, entry.targets, entry.retry_key, is_reply) for entry, is_reply in ports.receipts] == [
        ("New", [], "", False), ("New", [], "", False),
    ]
    assert effects == ["commit", "deliver", ("contact", BOT), "commit", "deliver", ("contact", BOT), "commit"]


@pytest.mark.asyncio
async def test_free_post_refusal_for_unjoined_room_does_not_deliver(posting):
    posts, ports, effects, _ = posting
    assert await posts.post(BOT, "Board", "Hello", None, "", None) == BotPostReceipt(
        "You are not in a room called Board. Your rooms: #Sales (sales).", True,
    )
    assert ports.receipts == []
    assert effects == ["commit"]


@pytest.mark.asyncio
async def test_free_context_touches_contact_before_an_empty_reply_is_refused(posting):
    posts, ports, effects, _ = posting
    assert posts.list_rooms(BOT) == (SALES,)
    assert effects == ["commit"]
    effects.clear()
    ports.messages.messages["wake"] = wake = message("wake")
    ports.messages.messages["private"] = message("private", room="not-joined")
    refused = posts.free_context(BOT, "", "private", needs_room=True)
    assert refused == BotPostReceipt("No message with that id in a room you are in or in your direct messages.", True)
    assert effects == ["commit"]

    context = posts.free_context(BOT, "", wake.id, needs_room=True)
    assert (context.address, context.asker, context.message) == (wake.target, wake.source, wake)
    assert await posts.reply(BOT, BotAnswerTarget(context.address, context.asker, wake.id, 0), "", None) == (
        BotPostReceipt("Nothing to post: text is empty.", True)
    )
    assert ports.receipts == []
    assert effects == ["commit", ("contact", BOT), "commit", "commit"]


@pytest.mark.asyncio
async def test_reply_named_address_resets_depth_while_the_group_preserves_it(posting):
    posts, ports, _, _ = posting
    wake = BotAnswerTarget("channel/sales", "human:mia@example.test", "wake", 2)
    assert await posts.reply(BOT, wake, "@bots follow up", None) == BotPostReceipt("Posted in the thread.")
    assert await posts.reply(BOT, wake, "@golf please take this", None) == BotPostReceipt("Posted in the thread.")
    assert [(entry.target, entry.targets, is_reply) for entry, is_reply in ports.receipts] == [
        (wake, ["golf", "another"], True), (replace(wake, depth=0), ["golf"], True),
    ]


class MemoryBotRooms:
    def __init__(self, messages):
        self.messages = messages
        self.room_queries = []
        self.searches = []

    def rooms(self, bot, requester, *, bot_self):
        if bot != BOT:
            return ()
        if bot_self:
            return (SALES, BotRoomName("board", "Board"))
        return (SALES, BotRoomName("lunch", "Lunch")) if requester == "human:mia@example.test" else ()

    def activity(self, rooms, since):
        return [("sales", 2)] if "sales" in rooms and since == 100 else []

    def recent(self, room, since, limit):
        return tuple(item for item in self.messages if item.target == f"channel/{room}" and item.timestamp >= since)[:limit]

    def matches(self, rooms, words, offset, limit):
        self.searches.append((rooms, words, offset, limit))
        return [item for item in self.messages if item.target.removeprefix("channel/") in rooms
                and all(word in item.payload["content"] for word in words)][offset:offset + limit]

    def read_room(self, request):
        self.room_queries.append(request)
        window = request.window
        return Page([item for item in self.messages if item.target == f"channel/{request.room}"]
                    [window.offset:window.offset + window.limit])


def test_bot_reads_only_the_requesters_rooms_and_batches_the_chosen_room():
    newest, oldest = message("newest"), message("oldest")
    ports = MemoryBotRooms([newest, oldest, message("private", room="board")])
    reads = BotRoomReads(MemoryWork([]), ports, ports)
    requester = "human:mia@example.test"

    def render(room, messages):
        return room.name, tuple(messages(1, 1))

    assert reads.read(BOT, requester, "sales", render) == ("sales", (oldest,))
    assert reads.read(BOT, requester, "board", render) == (SALES, BotRoomName("lunch", "Lunch"))
    assert reads.read(BOT, "openagents:dot", "board", lambda room, _: room.name) == "board"
    assert ports.room_queries == [RoomHistory("sales", LatestHistory(1, 1))]


def test_bot_room_activity_orders_latest_messages_in_each_room_and_keeps_quiet_rooms():
    newest, oldest = message("newest", timestamp=200), message("oldest", timestamp=150)
    ports = MemoryBotRooms([newest, oldest, message("old", timestamp=99)])
    reads = BotRoomReads(MemoryWork([]), ports, ports)

    def render(items):
        snapshot = 100 + 3600 * 1000
        return ([item.room.name for item in items(snapshot, 1)],
                [(item.room.name, item.count, item.recent) for item in items(snapshot, 0)])

    assert reads.activity(BOT, "human:mia@example.test", 1, render) == (
        ["lunch"], [("sales", 2, (oldest, newest)), ("lunch", 0, ())],
    )
    assert reads.activity(BOT, "human:guest@example.test", 1, render) is None


def test_bot_room_search_keeps_its_requesters_room_scope_across_batches():
    visible = message("quasar journal", room="sales")
    hidden = message("quasar journal", room="board")
    ports = MemoryBotRooms([hidden, visible])
    reads = BotRoomReads(MemoryWork([]), ports, ports)

    def render(rooms, batch):
        return tuple(rooms), tuple(batch(0, 1)), tuple(batch(1, 1))

    assert reads.search(BOT, "human:mia@example.test", ("quasar", "journal"), render) == (
        ("sales", "lunch"), (visible,), (),
    )
    assert ports.searches == [
        (("sales", "lunch"), ("quasar", "journal"), 0, 1),
        (("sales", "lunch"), ("quasar", "journal"), 1, 1),
    ]


@pytest.mark.parametrize(("wanted", "found"), [
    ("u-2", OTHER_MIA), ("som", SOM), ("@golf", GOLF), ("Golf", GOLF),
    ("Mia", AmbiguousPeerName((MIA, OTHER_MIA))), ("mia@example.test", UnknownPeer("mia@example.test")),
])
def test_a_peer_is_named_by_id_or_by_a_name_nobody_else_has(wanted, found):
    assert choose_peer(PEERS, wanted) == found


def test_a_person_named_as_a_bots_handle_makes_only_the_bare_name_ambiguous():
    person = BotPeer("u-4", "golf", "human:g@example.test")
    assert choose_peer((*PEERS, person), "@golf") == GOLF
    assert choose_peer((*PEERS, person), "golf") == AmbiguousPeerName((GOLF, person))


@pytest.mark.asyncio
@pytest.mark.parametrize(("wanted", "peer", "label"), [
    ("Som", SOM, "Som (id u-3)"), ("@golf", GOLF, "Golf (bot, id @golf)"),
])
async def test_a_bot_starts_a_direct_message_with_a_person_or_a_bot(posting, wanted, peer, label):
    posts, ports, effects, _ = posting

    receipt = await posts.post(BOT, "", "Hello", None, "k", "wake", person=wanted, depth=2)

    assert receipt == BotPostReceipt(f"Posted in your direct chat with {label}.")
    ((sent, is_reply),) = ports.receipts
    # The wake may be a room's message, so the DM does not answer it.
    assert sent.target == BotAnswerTarget("openagents:dot", peer.address, None, 2)
    assert (sent.targets, sent.room_mentions, sent.retry_key, is_reply) == (None, False, "k", False)
    assert effects == ["deliver", ("contact", BOT), "commit"]


@pytest.mark.asyncio
async def test_a_shared_name_is_refused_with_the_ids_and_posts_nothing(posting):
    posts, ports, effects, _ = posting
    assert await posts.post(BOT, "", "Hello", None, "", None, person="mia") == BotPostReceipt(
        "More than one has that name: Mia (id u-1), Mia (id u-2). Use the id.", True)
    assert (await posts.post(BOT, "sales", "Hello", None, "", None, person="Som")).error
    assert ports.receipts == []
    assert effects == ["commit", "commit"]


@pytest.mark.asyncio
async def test_a_bot_answers_a_direct_message_without_a_wake(posting):
    posts, ports, _, _ = posting
    asked = replace(message("dm", source=SOM.address), target="openagents:dot", visibility="direct")
    ports.messages.messages["dm"] = asked

    context = posts.free_context(BOT, "", "dm", needs_room=True)
    assert context == BotFreeContext("openagents:dot", SOM.address, asked)
    assert await posts.reply(BOT, BotAnswerTarget(context.address, context.asker, "dm", 0), "Done", None) == (
        BotPostReceipt("Posted in the thread."))
    assert posts.free_context(BOT, "", "", needs_room=True, person="Som") == BotFreeContext(
        "openagents:dot", SOM.address, peer=SOM)


@pytest.mark.parametrize(("source", "target"), [
    (SOM.address, "openagents:golf"),             # another bot's DM
    ("human:owner@example.test", SOM.address),    # its owner's DM with a person
    ("human:left@example.test", "openagents:dot"),  # somebody who left
])
def test_a_direct_message_that_is_not_the_bots_does_not_open(posting, source, target):
    posts, ports, effects, _ = posting
    ports.messages.messages["dm"] = replace(message("dm", source=source), target=target)
    assert posts.free_context(BOT, "", "dm", needs_room=True).error
    assert effects == ["commit"]


def test_an_earlier_bots_a_held_and_an_unusable_bots_message_do_not_open(posting):
    posts, ports, _, _ = posting

    def said(key, source, timestamp):
        ports.messages.messages[key] = replace(message(key, source=source, timestamp=timestamp),
                                               target="openagents:dot", visibility="direct")
        return posts.free_context(BOT, "", key, needs_room=True)

    ports.since, ports.held = 100, frozenset({"held"})
    assert said("before", SOM.address, 99).error
    assert "not been approved" in said("held", SOM.address, 123).text
    assert said("private", "openagents:secret", 123).error
    assert said("ours", GOLF.address, 123).since == 100


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "says", "error"), [
    (DirectOutcome.DELIVERED, "Posted in your direct chat with Golf (bot, id @golf).", False),
    (DirectOutcome.QUIETED, "It did not wake Golf: you two", False),
    (DirectOutcome.RUN_LIMIT, "It did not wake Golf: this chain", False),
    (DirectOutcome.HELD, "waits for a person's approval", False),
    (DirectOutcome.NOT_POSTED, "Not posted", True),
])
async def test_the_receipt_says_when_a_direct_message_woke_nobody(posting, outcome, says, error):
    posts, ports, _, _ = posting
    ports.outcome = outcome
    receipt = await posts.post(BOT, "", "Hello", None, "", None, person="@golf")
    assert says in receipt.text and receipt.error is error
