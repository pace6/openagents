"""Bridge rules exercised without a Workspace database or provider API."""

import json
from contextlib import nullcontext

import pytest

from app.business.bridges import (
    BridgeBinding, Bridges, PlatformBinding, RelayMessage, SlackSender, parse_lark, parse_slack, parse_telegram,
)
from app.business.conversations import AppendedMessage, Message

WORKSPACE = "workspace"
BINDING_ID = "b1xxxxxx-binding"
BOT_TOKEN = "bot-token"
POSTED = "workspace.message.posted"

LARK_MENTIONS = [
    {"key": "@_user_1", "id": {"open_id": "ou_BOT"}, "name": "OpenAgents Bot"},
    {"key": "@_user_2", "id": {"open_id": "ou_OTHER"}, "name": "Han Meimei"},
]


def slack(text, *, channel="C0CHAN", channel_type="channel", **thread):
    return parse_slack(BINDING_ID, BOT_TOKEN, "UBOT", {
        "type": "message", "text": text, "user": "U777", "channel": channel,
        "channel_type": channel_type, **thread,
    })


def lark(text, *, mentions=(), **thread):
    return parse_lark(BINDING_ID, "ou_BOT", "ou_USER1", {
        "content": json.dumps({"text": text}), "chat_id": "oc_chat1", "chat_type": "p2p",
        "message_type": "text", "mentions": list(mentions), **thread,
    })


def telegram(chat_id, text):
    return parse_telegram(BINDING_ID, chat_id, {"id": chat_id, "type": "private"}, {
        "id": 7, "is_bot": False, "first_name": "Jane", "username": "jane",
    }, text)


class MemoryBridge:
    def __init__(self, platform):
        self.binding_facts = BridgeBinding(BINDING_ID, platform, "agent-alpha", "feishu")
        self.rooms = {}
        self.posts = []
        self.sent = []
        self.outbound = {}
        self.pending_rooms = {}
        self.pending_posts = []
        self.operation = Bridges(self, self, self, self, self, self, self, self)

    def session(self):
        return nullcontext()

    def binding(self, binding_id):
        return self.binding_facts if binding_id == self.binding_facts.id else None

    def for_room(self, workspace_id, room):
        return self.outbound.get((workspace_id, room))

    def record_result(self, binding_id, error):
        pass

    def room(self, name):
        return name in self.rooms or name in self.pending_rooms

    def provision(self, name, title, master):
        self.pending_rooms[name] = (title, master)

    def builtin_assistant(self):
        return False

    def stage(self, post):
        timestamp = len(self.posts) + len(self.pending_posts) + 1
        message = Message(
            str(timestamp), WORKSPACE, POSTED, post.source, f"channel/{post.room}", timestamp,
            {"content": post.text, "message_type": "chat"}, {"integration": post.integration}, "channel",
        )
        self.pending_posts.append(message)
        return AppendedMessage(message, ())

    def write(self):
        pass

    def commit(self):
        self.rooms.update(self.pending_rooms)
        self.posts.extend(self.pending_posts)
        self.pending_rooms.clear()
        self.pending_posts.clear()

    def rollback(self):
        self.pending_rooms.clear()
        self.pending_posts.clear()

    def after_post(self, message):
        pass

    def display_name(self, binding_id, sender):
        user = sender.user_id if isinstance(sender, SlackSender) else sender.open_id
        return {"U777": "Jane Doe", "ou_USER1": "Li Lei"}[user]

    def send(self, binding, conversation, sender, text, *, is_agent):
        chat_id, root = conversation
        self.sent.append({"platform": binding.platform, "chat": chat_id, "root": root, "sender": sender, "text": text})

    def address(self, room, key):
        binding = PlatformBinding(BINDING_ID, self.binding_facts.platform, BOT_TOKEN, {})
        self.outbound[WORKSPACE, room] = (binding, key)

    def posted_in(self, room):
        return [message for message in self.posts if message.target == f"channel/{room}"]


@pytest.mark.parametrize(("text", "thread"), [
    ("Fix the login bug", {"ts": "111.1"}),
    ("It fails on Safari", {"ts": "111.2", "thread_ts": "111.1"}),
])
def test_slack_parse_assigns_top_level_and_reply_to_the_same_thread(text, thread):
    parsed = slack(text, **thread)

    assert parsed.conversation == "C0CHAN~111.1"


@pytest.mark.parametrize(("parsed", "conversation", "text"), [
    (lark("整理本周问题", message_id="om_1"), "oc_chat1~om_1", "整理本周问题"),
    (lark("按标签分组", message_id="om_2", root_id="om_1"), "oc_chat1~om_1", "按标签分组"),
    (lark("@_user_1 hello from feishu @_user_2", mentions=LARK_MENTIONS), "oc_chat1",
     "hello from feishu @Han Meimei"),
])
def test_lark_parse_assigns_the_topic_and_normalizes_mentions(parsed, conversation, text):
    assert (parsed.conversation, parsed.text) == (conversation, text)


def test_telegram_parse_uses_the_chat_and_sender():
    parsed = telegram(555, "hello agents")

    assert (parsed.conversation, parsed.sender.name) == ("555", "jane")


@pytest.mark.parametrize(("platform", "received", "room", "source", "text", "extra"), [
    ("telegram", telegram(555, "hello agents"), "ext-telegram-b1xxxxxx-555", "human:telegram-jane", "hello agents",
     {"platform": "telegram", "master": "agent-alpha"}),
    ("slack", slack("hello from slack <@UBOT>", channel="D0AAA", channel_type="im"),
     "ext-slack-b1xxxxxx-D0AAA", "human:slack-jane-doe", "hello from slack", {}),
    ("lark", lark("@_user_1 hello from feishu @_user_2", mentions=LARK_MENTIONS),
     "ext-lark-b1xxxxxx-oc_chat1", "human:lark-li-lei", "hello from feishu @Han Meimei", {}),
])
def test_receive_stages_one_platform_chat(platform, received, room, source, text, extra):
    bridge = MemoryBridge(platform)

    bridge.operation.receive(received)

    posted, = bridge.posted_in(room)
    assert posted.payload["content"] == text
    assert posted.source == source
    observed = {"platform": posted.metadata.get("integration", {}).get("platform"), "master": bridge.rooms[room][1]}
    assert {key: observed[key] for key in extra} == extra


@pytest.mark.parametrize(("platform", "received", "first", "second", "expected"), [
    ("slack", (
        slack("Fix the login bug", ts="111.1"),
        slack("It fails on Safari", ts="111.2", thread_ts="111.1"),
        slack("Draft the release notes", ts="222.1"),
    ), "ext-slack-b1xxxxxx-C0CHAN~111.1", "ext-slack-b1xxxxxx-C0CHAN~222.1", {
        "first_content": ["Fix the login bug", "It fails on Safari"], "second_count": 1,
        "titles": ("Slack: Fix the login bug", "Slack: Draft the release notes"),
    }),
    ("lark", (
        lark("整理本周问题", message_id="om_1"),
        lark("按标签分组", message_id="om_2", root_id="om_1"),
        lark("写发布说明", message_id="om_3"),
    ), "ext-lark-b1xxxxxx-oc_chat1~om_1", "ext-lark-b1xxxxxx-oc_chat1~om_3", {
        "first_count": 2, "second_count": 1,
    }),
])
def test_receive_keeps_a_platform_thread_in_its_own_room(platform, received, first, second, expected):
    bridge = MemoryBridge(platform)

    for message in received:
        bridge.operation.receive(message)

    first_posts = bridge.posted_in(first)
    observed = {
        "first_content": [message.payload["content"] for message in first_posts],
        "first_count": len(first_posts), "second_count": len(bridge.posted_in(second)),
        "titles": (bridge.rooms[first][0], bridge.rooms[second][0]),
    }
    assert {key: observed[key] for key in expected} == expected


def test_receive_does_not_echo_the_inbound_message():
    bridge = MemoryBridge("telegram")

    bridge.operation.receive(telegram(777, "do not echo me"))

    assert bridge.sent == []


@pytest.mark.parametrize(("platform", "key", "content", "expected"), [
    ("slack", "C0CHAN~111.1", "Fixed", {"platform": "slack", "chat": "C0CHAN", "root": "111.1", "text": "Fixed"}),
    ("lark", "oc_relay", "你好!", {"platform": "lark", "chat": "oc_relay", "sender": "agent-alpha", "text": "你好!"}),
    ("telegram", "999", "42 is the answer", {"platform": "telegram", "chat": "999", "sender": "agent-alpha", "text": "42 is the answer"}),
])
def test_relay_sends_chat_to_the_original_platform_conversation(platform, key, content, expected):
    bridge = MemoryBridge(platform)
    room = f"ext-{platform}-b1xxxxxx-{key}"
    bridge.address(room, key)

    bridge.operation.relay(RelayMessage(WORKSPACE, POSTED, "openagents:agent-alpha", f"channel/{room}",
                                       {"content": content, "message_type": "chat"}, None))

    sent, = bridge.sent
    assert {field: sent[field] for field in expected} == expected


@pytest.mark.parametrize(("room", "content", "kind"), [
    ("ext-telegram-b1xxxxxx-888", "Bash › ls", "status"),
    ("ext-telegram-b1xxxxxx-888", "Bash › ls", "thinking"),
    ("ext-telegram-b1xxxxxx-888", "Bash › ls", "todos"),
    ("general", "normal thread message", "chat"),
])
def test_relay_ignores_posts_outside_bridged_chat(room, content, kind):
    bridge = MemoryBridge("telegram")
    bridge.address("ext-telegram-b1xxxxxx-888", "888")

    bridge.operation.relay(RelayMessage(WORKSPACE, POSTED, "openagents:agent-alpha", f"channel/{room}",
                                       {"content": content, "message_type": kind}, None))

    assert bridge.sent == []
