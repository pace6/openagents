"""Who is told about a posted message: notices, their pushes, and the room push."""

from datetime import datetime, timedelta, timezone

import pytest

from app.business.access import Principal
from app.business.conversations import Message
from app.business.post_audience import (
    DmRefresh, IssueRoom, LinkedIssue, PostAudience, PushSender, UnreadDm,
)
from tests.unit.shared_facts import MemoryAccess, MemoryRooms, room_value

ADAM, MIA, VIC, OWNER = "adam@acme.test", "mia@acme.test", "vic@acme.test", "owner@example.com"
REQUESTER = "requester@acme.test"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
POSTED = "workspace.message.posted"
BOT = "openagents:agent-alpha"
ISSUE = LinkedIssue("issue-1", "Fix onboarding", None)


class Work:
    def __init__(self):
        self.effects, self.pending = [], []

    def open(self):
        self.pending = []

    def write(self):
        pass

    def after_commit(self, effect):
        self.pending.append(effect)

    def commit(self):
        for effect in self.pending:
            effect()
        self.pending = []

    def rollback(self):
        self.pending = []


class Memory:
    """Workspace facts, the notices written, and the pushes sent."""

    def __init__(self):
        self.people = {ADAM: "Adam", MIA: "Mia", VIC: "Vic", OWNER: "Owner", REQUESTER: "Requester"}
        self.rooms = {name: room_value(name, title=f"Title {name}") for name in
                      ("t1", "t2", "t3", "push-room", "all-ping", "snip", "bots-only", "issue-work")}
        self.viewers = {name: set(self.people) for name in self.rooms}
        self.viewers["t3"] = {MIA}
        self.viewers["all-ping"] = {ADAM, MIA}
        self.joined = {"push-room": (MIA, ADAM), "all-ping": (ADAM, MIA), "bots-only": (ADAM, MIA),
                       "t1": (OWNER,)}
        self.saved = {}
        self.issue_rooms = {"issue-work": IssueRoom("issue-work", (ISSUE,))}
        self.issue_viewers = {REQUESTER}
        self.unread = {}
        self.sent_refs = set()
        self.notices, self.refreshed, self.pushes, self.room_pushes = [], [], [], []

    # PostAudienceFacts
    def person_keys(self):
        keys = {}
        for email, name in self.people.items():
            keys[email.split("@")[0]] = email
            keys[name.lower()] = email
        return keys

    def display_name(self, email):
        return self.people.get(email)

    def member(self, email):
        return self.principals.get(email) if email in self.people else None

    def joined_people(self, room):
        return self.joined.get(room, ())

    def unread_dm(self, recipient, sender):
        return self.unread.get((recipient, sender))

    def persisted_post(self, message_id):
        return self.saved.get(message_id)

    def issue_room(self, room):
        return self.issue_rooms.get(room)

    def workspace_ref(self):
        return "acme"

    def completion_sent(self, ref, requester):
        return (ref, requester) in self.sent_refs

    # NotificationStaging, DmNotices, RoomPushDelivery
    def notify(self, workspace, draft, *, after_commit=None):
        self.notices.append(draft)
        if draft.kind == "dm":
            self.unread[(draft.recipient_email, draft.source)] = UnreadDm(f"n{len(self.notices)}", NOW)
        if draft.push:
            after_commit(lambda: self.pushes.append((draft.recipient_email, draft.reason or "task_completed")))
        return draft

    def refresh_dm(self, refresh, when):
        self.refreshed.append(refresh)

    def push(self, workspace, push):
        self.room_pushes.append(push)


def post(source, content, *, room="push-room", message_type="chat", payload=None, metadata=None,
         event_type=POSTED, target=None, visibility="channel"):
    body = {"content": content, "message_type": message_type, **(payload or {})}
    return Message("m1", "workspace", event_type, source, target or f"channel/{room}", 1, body,
                   dict(metadata or {}), visibility)


def tell(memory, message, *, now=NOW, person_notices=True):
    memory.principals = {email: Principal("human", email=email, role="member") for email in memory.people}
    access = MemoryAccess()
    for room, viewers in (memory.viewers | {"issue-work": memory.issue_viewers}).items():
        access.viewable_rooms.update((memory.principals[email], room) for email in viewers if email in memory.principals)
    PostAudience(Work(), memory, memory, memory, memory, lambda: now, MemoryRooms(memory.rooms.values()),
                 access).tell(message, person_notices=person_notices)


def told(memory):
    return [(n.kind, n.recipient_email, n.channel_name, n.title, n.message, n.link_url) for n in memory.notices]


def room_push(memory):
    return [(p.reason, sorted(p.recipients), p.sender) for p in memory.room_pushes]


def mention(email, room, title, text):
    return ("mention", email, room, title, text, None)


@pytest.mark.parametrize(("message", "notices", "pushes", "room"), [
    pytest.param(  # rows 19 and 32: a named person is told once; naming a bot is no mention;
        # the room is pushed as chat to everyone else
        post(f"human:{MIA}", "@agent-alpha @adam can you look?", room="t1", payload={"sender_email": MIA}),
        [mention(ADAM, "t1", "Mia พูดถึงคุณใน Title t1", "@agent-alpha @adam can you look?")], [(ADAM, "mention")],
        [("chat", [OWNER], PushSender("person", MIA))], id="named-person"),
    pytest.param(  # row 20: the composer's list, @key and @email each tell one person once
        post(f"human:{MIA}", f"@adam and @{VIC} please review", room="t2",
             payload={"sender_email": MIA, "mentioned_humans": [ADAM]}),
        [mention(ADAM, "t2", "Mia พูดถึงคุณใน Title t2", "@adam and @Vic please review"),
         mention(VIC, "t2", "Mia พูดถึงคุณใน Title t2", "@adam and @Vic please review")],
        [(ADAM, "mention"), (VIC, "mention")], [], id="two-people"),
    pytest.param(  # rows 24 and 25: @everyone tells the room's joined people, never the sender;
        # the room push leaves out everyone told, so no one is pushed twice
        post(f"human:{ADAM}", "@everyone please read", room="all-ping", payload={"sender_email": ADAM}),
        [mention(MIA, "all-ping", "Adam พูดถึงคุณใน Title all-ping", "@everyone please read")],
        [(MIA, "mention")], [], id="everyone"),
    pytest.param(  # rows 24 and 25: @all with the same person named tells them once
        post(f"human:{ADAM}", f"@all @{MIA} update", room="all-ping",
             payload={"sender_email": ADAM, "mentioned_humans": [MIA]}),
        [mention(MIA, "all-ping", "Adam พูดถึงคุณใน Title all-ping", "@all @Mia update")],
        [(MIA, "mention")], [], id="all-and-named"),
    pytest.param(  # rows 26 and 27: the snippet shows an @email as the display name
        post(f"human:{ADAM}", f"@{MIA} please review", room="snip",
             payload={"sender_email": ADAM, "mentioned_humans": [MIA]}),
        [mention(MIA, "snip", "Adam พูดถึงคุณใน Title snip", "@Mia please review")],
        [(MIA, "mention")], [], id="display-name-snippet"),
    pytest.param(  # only people who can view the room are told
        post(f"human:{MIA}", "@adam secret stuff", room="t3", payload={"sender_email": MIA, "mentioned_humans": [ADAM]}),
        [], [], [], id="cannot-view"),
    pytest.param(  # @bots tells no person
        post(f"human:{ADAM}", "@bots ช่วยตามลูกพี่ด้วย", room="bots-only", payload={"sender_email": ADAM}),
        [], [], [("chat", [MIA], PushSender("person", ADAM))], id="bots"),
    pytest.param(  # the sender's own device is never pushed about their own post
        post(f"human:{OWNER}", "@agent-alpha Please reply", room="t1", payload={"sender_id": OWNER}),
        [], [], [], id="own-device"),
])
def test_a_persons_room_post_tells_each_named_person_once(message, notices, pushes, room):
    memory = Memory()

    tell(memory, message)

    assert told(memory) == notices
    assert memory.pushes == pushes
    assert room_push(memory) == room


def test_a_copy_of_a_post_that_names_a_person_tells_and_pushes_no_one():
    # The "Ask an agent" copy of Mia's post: its own post effects do not run, and Adam was told by the original.
    memory = Memory()

    tell(memory, post(f"human:{MIA}", "@agent-alpha @adam can you look?", payload={"sender_email": MIA}),
         person_notices=False)

    assert told(memory) == []
    assert memory.pushes == []
    assert memory.room_pushes == []


def test_a_dm_tells_its_recipient_once_and_a_burst_refreshes_the_unread_notice():
    memory = Memory()

    # Row 21: a person's DM tells its recipient.
    tell(memory, post(f"human:{MIA}", "hello adam", target=f"human:{ADAM}", visibility="direct",
                      payload={"sender_name": "Mia"}))
    # Row 9: a bot's DM, then another inside the burst window.
    tell(memory, post(BOT, "first answer", target=f"human:{ADAM}", visibility="direct"))
    tell(memory, post(BOT, "second answer", target=f"human:{ADAM}", visibility="direct"),
         now=NOW + timedelta(minutes=1))

    assert told(memory) == [
        ("dm", ADAM, f"dm:human:{ADAM},human:{MIA}", "Mia ส่งข้อความถึงคุณ", "hello adam", None),
        ("dm", ADAM, f"dm:human:{ADAM},{BOT}", "agent-alpha ส่งข้อความถึงคุณ", "first answer", None),
    ]
    assert memory.refreshed == [
        DmRefresh("n2", "agent-alpha ส่งข้อความถึงคุณ", "second answer", f"dm:human:{ADAM},{BOT}"),
    ]
    assert memory.pushes == [(ADAM, "mention"), (ADAM, "mention")]
    assert memory.room_pushes == []


ROOM = [ADAM, MIA]
NAMED_BOT = PushSender("bot", "agent-alpha")
COMPLETION = ("issue_completed", REQUESTER, "issue-work", "agent-alpha finished work on your issue",
              "Fix onboarding\nFixed the issue.", "/acme/issues/issue-1")


def issue_reply(content="Fixed the issue.", *, payload=None, saved=None, claimed=REQUESTER, setup=None):
    """An agent's answer in an issue's room, and the facts behind it.

    The caller's copy names `claimed` as requester; the saved answer
    (`saved` metadata, None for the usual one) is what decides.
    """
    message = post(BOT, content, room="issue-work", payload=payload, metadata={"requester_email": claimed})
    persisted = post(BOT, content, room="issue-work", payload=payload,
                     metadata={"requester_email": "Requester@acme.test"} if saved is None else saved)
    return message, {"saved": persisted, "setup": setup}


AS_POSTED = {"saved": "as-posted", "setup": None}


@pytest.mark.parametrize(("message", "facts", "notices", "pushes", "room"), [
    pytest.param(  # rows 28 and 31: a named person gets one mention notice and push; no room push
        post(BOT, "@adam please review"), AS_POSTED,
        [mention(ADAM, "push-room", "agent-alpha พูดถึงคุณใน Title push-room", "@adam please review")],
        [(ADAM, "mention")], [], id="names-a-person"),
    pytest.param(  # row 29
        post(BOT, f"@agent-alpha @{ADAM} please review"), AS_POSTED,
        [mention(ADAM, "push-room", "agent-alpha พูดถึงคุณใน Title push-room", "@agent-alpha @Adam please review")],
        [(ADAM, "mention")], [], id="names-a-bot-and-a-person"),
    pytest.param(  # rows 30 and 33: no one named: one push to the room's people, naming the bot
        post(BOT, "The report is ready."), AS_POSTED, [], [], [("task_completed", ROOM, NAMED_BOT)],
        id="names-no-one"),
    pytest.param(  # an @-handle that names no one does not stop the room push
        post(BOT, "see @random-username"), AS_POSTED, [], [], [("task_completed", ROOM, NAMED_BOT)],
        id="names-an-unknown-handle"),
    pytest.param(  # a completed reply pushes as a completion, whatever the marker's case
        post(BOT, "Here is the answer", metadata={"status_kind": "COMPLETED"}), AS_POSTED, [], [],
        [("task_completed", ROOM, NAMED_BOT)], id="completed-reply"),
    pytest.param(  # the completion marker in the payload beats a status message's type
        post(BOT, "hi", message_type="status", payload={"status_kind": "completed"}), AS_POSTED, [], [],
        [("task_completed", ROOM, NAMED_BOT)], id="completed-status"),
    pytest.param(  # naming a bot is no mention push: the completion marker decides
        post(BOT, "done, over to you @agent-alpha", metadata={"status_kind": "completed"}), AS_POSTED, [], [],
        [("task_completed", ROOM, NAMED_BOT)], id="bot-mention-is-no-mention-push"),
    pytest.param(  # a failed turn pushes as an error
        post(BOT, "hi", metadata={"status_kind": "error"}), AS_POSTED, [], [], [("error", ROOM, NAMED_BOT)],
        id="error-kind"),
    pytest.param(
        post(BOT, "⚠️ OpenCode couldn't run", message_type="error"), AS_POSTED, [], [],
        [("error", ROOM, NAMED_BOT)], id="error-type"),
    pytest.param(  # a terminal session status pushes
        post(BOT, "Execution stopped by user", message_type="status"), AS_POSTED, [], [],
        [("status", ROOM, NAMED_BOT)], id="terminal-status"),
    pytest.param(  # a status that only uses the word "completed" pushes nothing
        post(BOT, "Run completed in 4s", message_type="status"), AS_POSTED, [], [], [], id="status-text"),
    pytest.param(  # thinking pushes nothing
        post(BOT, "planning next step…", message_type="thinking"), AS_POSTED, [], [], [], id="thinking"),
    pytest.param(  # intermediate tool output pushes nothing
        post(BOT, "Bash › cd /tmp\nfor f in $(grep -rliE 'foo' . 2>/dev/null); do\n  echo \"$f\"\ndone | head -20",
             message_type="status"), AS_POSTED, [], [], [], id="tool-output"),
    pytest.param(  # an event that is not a posted message tells no one
        post(BOT, "", event_type="workspace.agent.control"), AS_POSTED, [], [], [], id="not-a-message"),
    pytest.param(  # the person who asked for an issue's work is told once, with the issue's link
        *issue_reply(), [COMPLETION], [(REQUESTER, "task_completed")], [], id="issue-completed"),
    pytest.param(  # the requester the saved answer names, not the caller's copy; the link uses the number
        *issue_reply(claimed="spoofed@acme.test", saved={"requester_email": REQUESTER}, setup="numbered"),
        [COMPLETION[:5] + ("/acme/issues/7",)], [(REQUESTER, "task_completed")], [], id="saved-requester"),
    pytest.param(  # row 18: a completion that names its requester pushes once
        *issue_reply(f"Fixed it, @{REQUESTER}"),
        [mention(REQUESTER, "issue-work", "agent-alpha พูดถึงคุณใน Title issue-work", "Fixed it, @Requester"),
         COMPLETION[:4] + (f"Fix onboarding\nFixed it, @{REQUESTER}", COMPLETION[5])],
        [(REQUESTER, "mention")], [], id="completion-names-requester"),
    pytest.param(  # a second delivery of the same answer tells no one again
        *issue_reply(setup="already-told"), [], [], [], id="issue-already-told"),
    pytest.param(*issue_reply(payload={"message_type": "thinking"}), [], [], [], id="issue-thinking"),
    pytest.param(*issue_reply("Bash › cat file"), [], [], [], id="issue-tool-output"),
    pytest.param(*issue_reply(saved={"requester_email": REQUESTER, "status_kind": "failed"}), [], [], [],
                 id="issue-failed"),
    pytest.param(*issue_reply(saved={}), [], [], [], id="issue-no-requester"),
    pytest.param(*issue_reply(saved={"requester_email": "stranger@acme.test"}), [], [], [], id="issue-not-member"),
    pytest.param(*issue_reply(setup="private"), [], [], [], id="issue-private"),
    pytest.param(*issue_reply(setup="unlinked"), [], [], [], id="issue-unlinked"),
    pytest.param(*issue_reply(setup="other-workspace"), [], [], [], id="issue-other-workspace"),
])
def test_a_bots_room_post_tells_named_people_or_the_room_once(message, facts, notices, pushes, room):
    memory = Memory()
    memory.saved[message.id] = message if facts["saved"] == "as-posted" else facts["saved"]
    setup = facts["setup"]
    if setup == "numbered":
        memory.issue_rooms["issue-work"] = IssueRoom("issue-work", (LinkedIssue("issue-1", "Fix onboarding", 7),))
    if setup == "already-told":
        memory.sent_refs.add(("m1:issue-1", REQUESTER))
    if setup == "private":
        memory.issue_viewers.clear()
    if setup == "unlinked":
        memory.issue_rooms["issue-work"] = IssueRoom("issue-work", ())
    if setup == "other-workspace":
        memory.saved.clear()

    tell(memory, message)

    assert told(memory) == notices
    assert memory.pushes == pushes
    assert room_push(memory) == room
