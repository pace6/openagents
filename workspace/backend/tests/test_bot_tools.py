"""Issues for bots that call no MCP server of ours (routers/bot_tools.py, services/bot_issues.py)."""

import asyncio
import json
import re
import time
import uuid

from sqlalchemy import select

from app.models import Channel, CloudAgentConfig, Issue, IssueBoard, Node, User, WorkspaceMember, WorkspaceMembership
from app.services import bot_issues

import pytest

ASKER = "somchai@team.test"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    from app.config import config
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "test-session-secret-at-least-32-bytes")


def _team(db, ws, provider="changbot"):
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name="nok", owner_email=ASKER, status="online", display_name="นก"))
    cfg = CloudAgentConfig(id=str(uuid.uuid4()), workspace_id=ws["id"], agent_name="nok", provider=provider, model=provider, api_key="k")
    db.add(cfg)
    if not db.execute(select(Channel).where(Channel.workspace_id == ws["id"], Channel.name == "general")).scalar_one_or_none():
        db.add(Channel(id=str(uuid.uuid4()), workspace_id=ws["id"], name="general", title="general"))
    user = User(email=ASKER)
    db.add(user)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=ws["id"], user_id=user.id, role="member"))
    db.commit()
    return cfg


def _post(client, body):
    return client.post("/v1/bot-tools", json=body).json()["data"]


def test_a_run_carries_a_note_with_its_own_reference(workspace, db, monkeypatch):
    from app.services import cloud_agent, hermes_agent
    cfg = _team(db, workspace)
    sent = []

    async def fake_run(target, text, session_key, event_id, notes):
        sent.append(text)
        return "ok"

    async def fake_post(*_a, **_k):
        return None

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    event = {"id": "evt-1", "source": f"human:{ASKER}", "target": "channel/general", "metadata": {},
             "payload": {"content": "@nok เปิด issue ให้หน่อย"}, "timestamp": int(time.time() * 1000)}
    target = hermes_agent.RunTarget(root="https://hermes.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, cfg, 0, target))
    (text,) = sent
    assert "/v1/bot-tools" in text and text.rstrip().endswith("@nok เปิด issue ให้หน่อย")
    reference = re.search(r'"reference": "([^"]+)"', text).group(1)
    from app.services.grokbot_agent import _unsign
    assert _unsign(bot_issues.RUN_PURPOSE, reference)["a"] == cfg.id


def test_a_run_opens_an_issue_for_the_asker_on_a_board_it_makes(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    got = _post(client, {"reference": ref, "tool": "workspace_create_issue",
                         "args": {"title": "ยอดตก", "board": "ขาย", "create_board": True, "assignee": "asker"}})
    assert got["ok"] is True and "#1" in got["text"]
    db.expire_all()
    issue = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"])).scalar_one()
    board = db.execute(select(IssueBoard).where(IssueBoard.workspace_id == workspace["id"])).scalar_one()
    assert issue.created_by == "openagents:nok" and issue.assignee == f"human:{ASKER}" and issue.board_id == board.id
    listed = _post(client, {"reference": ref, "tool": "workspace_list_boards", "args": {}})
    assert "ขาย" in listed["text"]


def test_a_run_writes_to_the_knowledge_base_and_reads_it_back(client, workspace, db, monkeypatch):
    from app import cache
    from app.models import KnowledgeEntry
    from app.services.agent_stream import ui_wake_channel

    cfg = _team(db, workspace)
    published = []
    monkeypatch.setattr(cache, "publish_event", lambda channel, body: published.append((channel, body)))
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    made = _post(client, {"reference": ref, "tool": "workspace_create_knowledge",
                          "args": {"title": "วันหยุดบริษัท", "content": "หยุด 10 ถึง 13 ธันวาคม"}})
    assert made["ok"] is True
    db.expire_all()
    entry = db.execute(select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == workspace["id"])).scalar_one()
    assert (entry.owner, entry.visibility) == ("openagents:nok", "public")
    edited = _post(client, {"reference": ref, "tool": "workspace_update_knowledge",
                            "args": {"id": entry.id, "content": "หยุด 11 ถึง 13 ธันวาคม"}})
    assert edited["ok"] is True
    read = _post(client, {"reference": ref, "tool": "workspace_read_knowledge", "args": {"id": entry.id}})
    assert "หยุด 11 ถึง 13 ธันวาคม" in read["text"]
    page = client.get("/v1/events", params={"network": workspace["id"], "type": "workspace.knowledge"},
                      headers={"X-Workspace-Token": workspace["token"]})
    assert page.status_code == 200, page.text
    events = page.json()["data"]["events"]
    assert [event["type"] for event in events] == ["workspace.knowledge.created", "workspace.knowledge.updated"]
    assert all(event["source"] == "openagents:nok" and event["target"] == "core"
               and event["payload"]["entry_id"] == entry.id for event in events)
    panel = ui_wake_channel(workspace["id"])
    assert [json.loads(body)["topics"] for channel, body in published if channel == panel] == [
        ["knowledge"], ["discover"], ["knowledge"], ["discover"],
    ]
    assert not [body for channel, body in published if channel == f"ws:{workspace['id']}:events"]


def test_a_bot_with_the_tool_is_told_the_tool_alone_never_a_url_to_post():
    note = bot_issues.run_note("ref", tool_only=True)
    assert "workspace_issue tool" in note and "workspace_list_issues" in note and "ref" in note
    assert "workspace_create_knowledge" in note and "workspace_update_knowledge" in note
    assert "POST" not in note and "Never curl" in note
    assert "POST" in bot_issues.run_note("ref")


def test_pixel_bot_runs_carry_the_tool_only_note():
    from app.services.changbot_agent import _pixelbot_target
    assert _pixelbot_target("tok").issue_tool is True


def test_a_run_lists_the_issues_open_ones_first_by_board_and_by_asker(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "ยอดตก", "assignee": "asker"}})
    _post(client, {"reference": ref, "tool": "workspace_create_issue",
                   "args": {"title": "หน้าเว็บช้า", "board": "เว็บ", "create_board": True}})
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "ปิดแล้ว"}})
    db.expire_all()
    done = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"], Issue.title == "ปิดแล้ว")).scalar_one()
    done.status = "closed"
    db.commit()

    got = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {}})
    assert got["ok"] is True and "ยอดตก" in got["text"] and "หน้าเว็บช้า" in got["text"] and "ปิดแล้ว" not in got["text"]
    assert "#1 ยอดตก | open | Team issues | " in got["text"]
    assert "ปิดแล้ว" in _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"status": "all"}})["text"]
    by_board = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"board": "เว็บ"}})["text"]
    assert "หน้าเว็บช้า" in by_board and "ยอดตก" not in by_board
    mine = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"assignee": "asker"}})["text"]
    assert "ยอดตก" in mine and "หน้าเว็บช้า" not in mine
    assert _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"board": "ไม่มี"}})["ok"] is False
    one = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"limit": 1}})["text"]
    cursor = re.search(r"^Cursor: (\S+)$", one, re.M).group(1)
    two = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {"limit": 1, "cursor": cursor}})["text"]
    assert "2 matching" in one and "2 matching" in two
    assert set(re.findall(r"^#\d+", one + "\n" + two, re.M)) == {"#1", "#2"}
    assert "Cursor:" not in two


def test_a_run_closes_moves_and_reassigns_an_issue_by_number(client, workspace, db):
    from app.models import IssueComment
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "ยอดตก", "board": "เว็บ", "create_board": True}})
    upd = lambda args: _post(client, {"reference": ref, "tool": "workspace_update_issue", "args": args})

    got = upd({"number": 1, "status": "closed", "board": "Team issues", "assignee": "asker"})
    assert got["ok"] is True and "#1" in got["text"] and "open → closed" in got["text"]
    db.expire_all()
    issue = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"])).scalar_one()
    assert issue.status == "closed" and issue.board_id is None and issue.assignee == f"human:{ASKER}"
    kinds = {c.kind for c in db.execute(select(IssueComment).where(IssueComment.issue_id == issue.id)).scalars()}
    assert {"status", "activity"} <= kinds
    assert "nothing changed" in upd({"number": 1, "status": "closed"})["text"]
    assert "#1" in upd({"number": "#1", "status": "open"})["text"]
    assert upd({"number": 99, "status": "closed"})["ok"] is False
    assert upd({"number": 1, "status": "gone"})["ok"] is False
    assert upd({"number": 1, "board": "ไม่มี"})["ok"] is False


def test_a_run_may_not_give_away_an_issue_neither_it_nor_its_asker_holds(client, workspace, db):
    cfg = _team(db, workspace)
    db.add(Issue(workspace_id=workspace["id"], number=1, title="ของคนอื่น", created_by="human:other@team.test"))
    db.commit()
    stranger = bot_issues.run_reference(cfg, "channel/general", "human:someone@team.test")
    got = _post(client, {"reference": stranger, "tool": "workspace_update_issue", "args": {"number": 1, "assignee": "none"}})
    assert got["ok"] is False and "opened" in got["text"]
    closed = _post(client, {"reference": stranger, "tool": "workspace_update_issue", "args": {"number": 1, "status": "closed"}})
    assert closed["ok"] is True


def test_a_forged_or_stale_reference_does_nothing(client, workspace, db, monkeypatch):
    cfg = _team(db, workspace)
    assert _post(client, {"reference": "x.y", "tool": "workspace_list_boards"})["ok"] is False
    ref = bot_issues.run_reference(cfg, "channel/general", "")
    from app.services import grokbot_agent
    real = time.time
    monkeypatch.setattr(grokbot_agent.time, "time", lambda: real() + bot_issues.RUN_AGE + 60)
    assert _post(client, {"reference": ref, "tool": "workspace_list_boards"})["ok"] is False


def test_a_removed_bot_cannot_use_its_reference(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", "")
    db.get(WorkspaceMember, (workspace["id"], "nok")).status = "removed"
    db.commit()
    assert _post(client, {"reference": ref, "tool": "workspace_list_boards"})["ok"] is False


def test_without_a_secret_a_run_goes_on_without_the_note(workspace, db, monkeypatch):
    from app.config import config
    from app.services import cloud_agent, hermes_agent
    cfg = _team(db, workspace)
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "")
    sent = []

    async def fake_run(target, text, session_key, event_id, notes):
        sent.append(text)
        return "ok"

    async def fake_post(*_a, **_k):
        return None

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    event = {"id": "evt-2", "source": f"human:{ASKER}", "target": "channel/general", "metadata": {},
             "payload": {"content": "@nok hi"}, "timestamp": int(time.time() * 1000)}
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, cfg, 0, hermes_agent.RunTarget(root="https://h.test/v1", api_key="k")))
    assert sent and "/v1/bot-tools" not in sent[0]


def test_a_connector_agent_opens_one_with_its_token(client, workspace, db):
    _team(db, workspace)
    h = {"X-Workspace-Token": workspace["token"]}
    got = client.post(f"/v1/bot-tools/agent?network={workspace['id']}", headers=h, json={
        "agent_name": "nok", "channel": "general", "requester": ASKER, "tool": "workspace_create_issue",
        "args": {"title": "ตรวจสต็อก", "assignee": "asker"}}).json()["data"]
    assert got["ok"] is True
    db.expire_all()
    assert db.execute(select(Issue.assignee).where(Issue.workspace_id == workspace["id"])).scalar_one() == f"human:{ASKER}"
    assert client.post(f"/v1/bot-tools/agent?network={workspace['id']}", json={
        "agent_name": "nok", "channel": "general", "tool": "workspace_list_boards"}).status_code == 403
    assert client.post(f"/v1/bot-tools/agent?network={workspace['id']}", headers=h, json={
        "agent_name": "ghost", "channel": "general", "tool": "workspace_list_boards"}).status_code == 404



def test_a_run_moves_an_issue_to_verifying_and_it_stays_among_the_active(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "รูปไม่ถึงบอท"}})
    got = _post(client, {"reference": ref, "tool": "workspace_update_issue", "args": {"number": 1, "status": "verifying"}})
    assert got["ok"] is True and "open → verifying" in got["text"]
    active = _post(client, {"reference": ref, "tool": "workspace_list_issues", "args": {}})["text"]
    assert "#1 รูปไม่ถึงบอท | verifying" in active
    assert "รูปไม่ถึงบอท" in _post(client, {"reference": ref, "tool": "workspace_list_issues",
                                           "args": {"status": "verifying"}})["text"]


# -- Comments and the description (Pixel Team #47) ---------------------------

def test_a_run_comments_on_an_issue_and_its_people_are_told(client, workspace, db):
    from app.models import IssueComment, NotificationRecord
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "ยอดตก", "assignee": "asker"}})
    got = _post(client, {"reference": ref, "tool": "workspace_comment_issue",
                         "args": {"number": "#1", "text": "ตรวจแล้ว ยอดตกเพราะ Shopee ปิดร้าน @nok"}})
    assert got["ok"] is True and "#1" in got["text"]
    db.expire_all()
    issue = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"])).scalar_one()
    (comment,) = db.execute(select(IssueComment).where(IssueComment.issue_id == issue.id,
                                                       IssueComment.kind == "comment")).scalars()
    assert (comment.author, comment.author_name) == ("openagents:nok", "นก") and "Shopee" in comment.content
    told = db.execute(select(NotificationRecord).where(NotificationRecord.recipient_email == ASKER,
                                                       NotificationRecord.kind == "issue")).scalar_one()
    assert told.title == "นก commented on ยอดตก"
    # A bot's @nok hands no one work: no thread is started for it.
    assert db.execute(select(Channel).where(Channel.workspace_id == workspace["id"],
                                            Channel.name.startswith("issue-work-"))).first() is None
    assert _post(client, {"reference": ref, "tool": "workspace_comment_issue", "args": {"number": 1, "text": " "}})["ok"] is False
    assert _post(client, {"reference": ref, "tool": "workspace_comment_issue", "args": {"number": 9, "text": "x"}})["ok"] is False


def test_a_run_rewrites_a_description_and_reads_the_issue_back(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    _post(client, {"reference": ref, "tool": "workspace_create_issue", "args": {"title": "ยอดตก", "description": "ดูช่อง Shopee"}})
    upd = _post(client, {"reference": ref, "tool": "workspace_update_issue",
                         "args": {"number": 1, "description": "ดูช่อง Shopee และ Lazada"}})
    assert upd["ok"] is True and "description rewritten" in upd["text"]
    assert "nothing changed" in _post(client, {"reference": ref, "tool": "workspace_update_issue",
                                               "args": {"number": 1, "description": "ดูช่อง Shopee และ Lazada"}})["text"]
    _post(client, {"reference": ref, "tool": "workspace_comment_issue", "args": {"number": 1, "text": "Lazada ปกติดี"}})
    _post(client, {"reference": ref, "tool": "workspace_update_issue", "args": {"number": 1, "status": "verifying"}})
    read = _post(client, {"reference": ref, "tool": "workspace_read_issue", "args": {"number": 1}})
    assert read["ok"] is True
    text = read["text"]
    assert text.startswith("#1 ยอดตก | verifying | Team issues | no one | opened by นก")
    assert "ดูช่อง Shopee และ Lazada" in text and "- นก (" in text and "Lazada ปกติดี" in text
    assert "open → verifying" not in text      # status changes are not comments
    assert _post(client, {"reference": ref, "tool": "workspace_read_issue", "args": {"number": 2}})["ok"] is False


def test_a_connector_agent_reads_and_comments_with_its_token(client, workspace, db):
    _team(db, workspace)
    h = {"X-Workspace-Token": workspace["token"]}
    call = lambda tool, args: client.post(f"/v1/bot-tools/agent?network={workspace['id']}", headers=h, json={
        "agent_name": "nok", "channel": "general", "requester": ASKER, "tool": tool, "args": args}).json()["data"]
    call("workspace_create_issue", {"title": "ตรวจสต็อก"})
    assert call("workspace_comment_issue", {"number": 1, "text": "เหลือ 3 ชิ้น"})["ok"] is True
    assert "เหลือ 3 ชิ้น" in call("workspace_read_issue", {"number": 1})["text"]


# -- The rooms a bot is in (Pixel Team #34) ----------------------------------

def _rooms_world(db, ws):
    """nok is in #sales (public), #board (private, only the boss) and #lunch (public, quiet);
    #hr is public but nok is not in it."""
    from app.models import ChannelHumanMember, ChannelMember, EventRecord
    cfg = _team(db, ws)
    boss = User(email="boss@team.test")
    db.add(boss)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=ws["id"], user_id=boss.id, role="member"))
    now = int(time.time() * 1000)
    for name, title, vis, nok_in in (("sales", "ฝ่ายขาย", "public", True), ("board", "บอร์ด", "private", True),
                                     ("lunch", "ข้าวเที่ยง", "public", True), ("hr", "HR", "public", False)):
        ch = Channel(id=str(uuid.uuid4()), workspace_id=ws["id"], name=name, title=title, visibility=vis, status="active")
        db.add(ch)
        db.flush()
        if nok_in:
            db.add(ChannelMember(channel_id=ch.id, agent_name="nok"))
        if name == "board":
            db.add(ChannelHumanMember(channel_id=ch.id, user_email="boss@team.test"))
    said = (("sales", "ยอดขายเดือนนี้ 1.2 ล้าน", 60_000), ("board", "แผนปลดพนักงานลับ", 50_000),
            ("hr", "วันหยุดปีใหม่", 40_000), ("sales", "status line", 30_000), ("lunch", "เก่ามาก", 3 * 86_400_000))
    for i, (room, text, ago) in enumerate(said):
        db.add(EventRecord(id=f"m{i}", network_id=ws["id"], type="workspace.message.posted",
                           source="human:boss@team.test", target=f"channel/{room}", timestamp=now - ago,
                           payload={"content": text, "message_type": "status" if text == "status line" else "chat"},
                           metadata_={}))
    db.commit()
    return cfg


def _ask(client, cfg, asker, tool, args):
    ref = bot_issues.run_reference(cfg, "channel/sales", f"human:{asker}")
    return _post(client, {"reference": ref, "tool": tool, "args": args})


def test_a_bot_tells_its_rooms_activity_without_a_private_room_the_asker_is_not_in(client, workspace, db):
    cfg = _rooms_world(db, workspace)
    got = _ask(client, cfg, ASKER, "workspace_room_activity", {})
    assert got["ok"] is True
    text = got["text"]
    assert "#ฝ่ายขาย (1 messages)" in text and "ยอดขายเดือนนี้" in text
    assert "บอร์ด" not in text and "ปลดพนักงาน" not in text      # private, and somchai is not in it
    assert "วันหยุดปีใหม่" not in text                          # public, but nok is not in #hr
    assert "status line" not in text and "Quiet in that time: #ข้าวเที่ยง" in text
    boss = _ask(client, cfg, "boss@team.test", "workspace_room_activity", {})["text"]
    assert "แผนปลดพนักงานลับ" in boss                           # the boss is in #board


def test_a_bot_reads_one_of_its_rooms_and_searches_them(client, workspace, db):
    cfg = _rooms_world(db, workspace)
    room = _ask(client, cfg, ASKER, "workspace_read_room", {"room": "#ฝ่ายขาย"})
    assert room["ok"] is True and "ยอดขายเดือนนี้" in room["text"]
    denied = _ask(client, cfg, ASKER, "workspace_read_room", {"room": "board"})
    assert denied["ok"] is False and "ปลดพนักงาน" not in denied["text"] and "#บอร์ด" not in denied["text"]
    found = _ask(client, cfg, ASKER, "workspace_search_rooms", {"query": "ยอดขาย"})
    assert "#ฝ่ายขาย" in found["text"] and "1.2 ล้าน" in found["text"]
    assert "ปลดพนักงาน" not in _ask(client, cfg, ASKER, "workspace_search_rooms", {"query": "พนักงาน"})["text"]


def test_room_pages_keep_whole_messages_and_real_ids(client, workspace, db, monkeypatch):
    from app.config import config
    from app.models import EventRecord

    cfg = _rooms_world(db, workspace)
    big = "first line\n" + "x" * 400 + "\nlast line"
    earlier = db.get(EventRecord, "m0")
    latest = earlier.timestamp
    earlier.payload = {**earlier.payload, "sender_email": ASKER}
    db.add(EventRecord(id="big-record", network_id=workspace["id"], type="workspace.message.posted",
                       source=f"human:{ASKER}", target="channel/sales", timestamp=latest + 1,
                       payload={"content": big, "sender_display_name": "Display [Name] @ Team"}))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 240, raising=False)
    first = _ask(client, cfg, ASKER, "workspace_read_room", {"room": "sales"})["text"]
    assert "big-record" in first and big in first and "ยอดขายเดือนนี้" not in first
    assert "[Display Name @ Team]" in first and ASKER not in first
    cursor = re.search(r"^Cursor: (\S+)$", first, re.M).group(1)
    second = _ask(client, cfg, ASKER, "workspace_read_room", {"room": "sales", "cursor": cursor})["text"]
    assert "(id m0)" in second and "ยอดขายเดือนนี้" in second and "big-record" not in second
    assert "[somchai]" in second and ASKER not in second
    assert "Cursor:" not in second


def test_run_rejects_nul_on_knowledge_create_and_update(client, workspace, db):
    cfg = _team(db, workspace)
    ref = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    body = {"reference": ref, "tool": "workspace_create_knowledge"}
    bad = client.post("/v1/bot-tools", json={**body, "args": {"title": "NUL", "content": "a\x00b"}})
    assert bad.status_code == 400 and "U+0000" in bad.json()["message"]
    good = _post(client, {**body, "args": {"title": "Original", "content": "original"}})
    entry_id = re.search(r"id ([\w-]+)", good["text"]).group(1)
    bad = client.post("/v1/bot-tools", json={"reference": ref, "tool": "workspace_update_knowledge",
                                            "args": {"id": entry_id, "content": "a\x00b"}})
    assert bad.status_code == 400 and "U+0000" in bad.json()["message"]
    read = _post(client, {"reference": ref, "tool": "workspace_read_knowledge", "args": {"id": entry_id}})
    assert read["ok"] and "original" in read["text"]


def test_issue_pages_split_description_and_keep_long_comment_whole(client, workspace, db, monkeypatch):
    from app.config import config
    from app.models import IssueComment

    cfg = _team(db, workspace)
    description = "[description begins]" + "a" * 400 + "[description ends]"
    long_comment = "a long comment " + "b" * 450 + " ends here"
    issue = Issue(workspace_id=workspace["id"], number=17, title="Paged issue", description=description,
                  created_by=f"human:{ASKER}")
    db.add(issue)
    db.flush()
    db.add(IssueComment(id="long-comment", issue_id=issue.id, author=f"human:{ASKER}",
                        author_name="Display [Name] @ Team", kind="comment", content=long_comment))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 240, raising=False)
    pages = []
    args = {"number": 17}
    for _ in range(15):
        text = _ask(client, cfg, ASKER, "workspace_read_issue", args)["text"]
        pages.append(text)
        match = re.search(r"^Cursor: (\S+)$", text, re.M)
        if not match:
            break
        args["cursor"] = match.group(1)
    chunks = [page.split("\n", 1)[1].rsplit("\nMore: ", 1)[0] for page in pages if "\nMore: " in page]
    assert "".join(chunks) == description
    assert sum(long_comment in page and "long-comment" in page for page in pages) == 1
    assert any("Display Name @ Team" in page and "id long-comment" in page for page in pages)
    assert all(ASKER not in page for page in pages)
    assert "Cursor:" not in pages[-1]

    db.add(IssueComment(id="bot-comment", issue_id=issue.id, author="openagents:golf",
                        author_name="Golf", kind="comment", content="A bot comment"))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 2000)
    read = _ask(client, cfg, ASKER, "workspace_read_issue", {"number": 17})["text"]
    assert "@golf" in read and "id bot-comment" in read


def _pages(client, cfg, tool, args):
    args = dict(args)
    seen = set()
    while True:
        result = _ask(client, cfg, ASKER, tool, args)
        assert result["ok"], result
        text = result["text"]
        yield text
        match = re.search(r"^Cursor: (\S+)$", text, re.M)
        if not match:
            break
        cursor = match.group(1)
        assert cursor not in seen
        seen.add(cursor)
        args["cursor"] = cursor


def test_room_search_goes_past_2000_matches_text_only_and_pages(client, workspace, db, monkeypatch):
    from app.config import config
    from app.models import EventRecord

    cfg = _rooms_world(db, workspace)
    latest = db.get(EventRecord, "m0").timestamp
    def row(i, content, **payload):
        return EventRecord(id=f"history-{i}", network_id=workspace["id"], type="workspace.message.posted",
                           source=f"human:{ASKER}", target="channel/sales", timestamp=latest + i,
                           payload={"content": content, **payload})

    db.add_all(row(i, "other", unrelated="unique_needle") for i in range(1, 2003))
    db.add_all((row(-1, "Unique_Needle " + "a" * 140), row(-2, "unique_needle " + "b" * 140),
                row(-3, "uniqueXneedle"), row(-4, "unique_needle", message_type="status")))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 290)
    pages = list(_pages(client, cfg, "workspace_search_rooms", {"query": "unique_needle"}))
    assert len(pages) == 2
    assert re.findall(r"\(id (history-[^)]+)\)", "\n".join(pages)) == ["history--1", "history--2"]


def test_room_activity_pages_by_room_with_message_ids(client, workspace, db, monkeypatch):
    from app.config import config
    from app.models import EventRecord

    cfg = _rooms_world(db, workspace)
    now = int(time.time() * 1000)
    db.add(EventRecord(id="lunch-today", network_id=workspace["id"], type="workspace.message.posted",
                       source=f"human:{ASKER}", target="channel/lunch", timestamp=now, payload={"content": "lunch " + "a" * 120}))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 310)
    pages = list(_pages(client, cfg, "workspace_room_activity", {}))
    assert len(pages) == 2
    assert "lunch-today" in pages[0] and "(id m0)" in pages[1]
    assert sum(page.count("(id m0)") for page in pages) == 1


def test_boards_page_and_reuse_board_id(client, workspace, db, monkeypatch):
    from app.config import config

    cfg = _team(db, workspace)
    boards = [IssueBoard(id=str(uuid.uuid4()), workspace_id=workspace["id"], name=f"Board {i} " + "n" * 80,
                         created_by=f"human:{ASKER}")
              for i in range(6)]
    db.add_all(boards)
    db.flush()
    db.add(Issue(workspace_id=workspace["id"], board_id=boards[0].id, number=17,
                 title="On this board", created_by=f"human:{ASKER}"))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 290)
    pages = list(_pages(client, cfg, "workspace_list_boards", {}))
    assert len(pages) > 1
    ids = re.findall(r"\(id ([^)]+)\)", "\n".join(pages))
    assert len(ids) == 7 and set(ids) == {"team", *(board.id for board in boards)}
    assert "On this board" in _ask(client, cfg, ASKER, "workspace_list_issues", {"board": boards[0].id})["text"]


def test_list_files_and_read_text_reassemble_every_character(client, workspace, db, monkeypatch, tmp_path):
    from app.config import config
    from app.models import FileRecord
    from app.storage import LocalFileStore

    cfg = _team(db, workspace)
    store = LocalFileStore(str(tmp_path))
    monkeypatch.setattr("app.storage._store", store)
    text = "\n" + "ก\n" * 245 + "\nend\n"
    for i in range(7):
        name = f"file-{i}-" + "k" * 70 + ".txt"
        fid = f"fixture-file-{i}"
        key = store.save(workspace["id"], fid, name, text.encode())
        db.add(FileRecord(id=fid, workspace_id=workspace["id"], filename=name, content_type="text/plain",
                          storage_key=key, size=len(text.encode()), owner=f"human:{ASKER}",
                          uploaded_by=f"human:{ASKER}", visibility="public"))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 320)
    listing = list(_pages(client, cfg, "workspace_list_files", {}))
    assert len(listing) > 1
    assert re.findall(r"file_id (fixture-file-\d)", "\n".join(listing)) == [f"fixture-file-{i}" for i in range(7)]
    parts = list(_pages(client, cfg, "workspace_read_file", {"file_id": "fixture-file-0"}))
    decoded = [part.split("\n", 1)[1].rsplit("\nMore: " if "\nMore: " in part else "\nNo more ", 1)[0] for part in parts]
    assert len(parts) > 1 and "".join(decoded) == text


def test_knowledge_search_covers_older_bodies_and_knowledge_read_pages(client, workspace, db, monkeypatch):
    from app.config import config
    from app.models import KnowledgeBody, KnowledgeEntry
    from datetime import datetime, timedelta, timezone

    cfg = _team(db, workspace)
    now = datetime.now(timezone.utc)
    content = "\n" + "ก\n" * 210 + "old%needle\n"
    for i in range(205):
        key = f"kb-{i:03}"
        db.add(KnowledgeEntry(id=key, workspace_id=workspace["id"], slug=key, title=f"Reference {i}",
                              created_by=f"human:{ASKER}", visibility="public", updated_at=now + timedelta(seconds=i)))
    db.flush()
    db.add_all(KnowledgeBody(entry_id=f"kb-{i:03}", content=content if i < 2 else "other") for i in range(205))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 280)
    hits = list(_pages(client, cfg, "workspace_search_knowledge", {"query": "old%needle"}))
    assert re.findall(r"- id (kb-\d+)", "\n".join(hits)) == ["kb-001", "kb-000"]
    listed = list(_pages(client, cfg, "workspace_search_knowledge", {"query": ""}))
    assert re.findall(r"- id (kb-\d+)", "\n".join(listed)) == [f"kb-{i:03}" for i in reversed(range(205))]
    parts = list(_pages(client, cfg, "workspace_read_knowledge", {"id": "kb-000"}))
    decoded = [part.split("\n", 1)[1].rsplit("\nMore: " if "\nMore: " in part else "\nNo more ", 1)[0] for part in parts]
    assert len(parts) > 1 and "".join(decoded) == content


def test_a_guest_asking_learns_nothing_of_the_rooms(client, workspace, db):
    cfg = _rooms_world(db, workspace)
    got = _ask(client, cfg, "guest@outside.test", "workspace_room_activity", {})
    assert "ยอดขาย" not in got["text"] and "no room" in got["text"]


def test_the_run_note_names_the_room_tools():
    note = bot_issues.run_note("ref", tool_only=True)
    assert "workspace_room_activity" in note and "workspace_search_knowledge" in note
