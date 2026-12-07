"""The team's knowledge base handed to a bot with its work (app/services/bot_knowledge.py)."""

import asyncio
import time
import uuid
from types import SimpleNamespace

from app.boundary.bot_resource_access import knowledge_reader
from app.boundary.conversations import knowledge_context_for
from app.models import KnowledgeBody, KnowledgeEntry, ResourceGrant, WorkspaceMember
from app.services import bot_knowledge

OWNER = "somchai@team.test"


def _bot(db, ws, name="nok", owner=OWNER):
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name=name, owner_email=owner, status="online"))
    db.commit()


def _entry(db, ws, title, text, visibility="public", owner=None):
    entry_id = str(uuid.uuid4())
    db.add(KnowledgeEntry(id=entry_id, workspace_id=ws["id"], slug=entry_id, title=title,
                          created_by=owner or "human:someone@team.test", owner=owner, visibility=visibility))
    db.flush()
    db.add(KnowledgeBody(entry_id=entry_id, content=text))
    db.commit()
    return entry_id


def test_a_small_knowledge_base_goes_along_whole(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน ต้องมีใบเสร็จ")
    _entry(db, workspace, "เวลาทำการ", "เปิด 9 โมงถึง 6 โมงเย็น")
    got = knowledge_context_for(db, workspace["id"], "nok", "@nok ลูกค้าขอคืนเงินได้กี่วัน")
    assert "## นโยบายคืนเงิน" in got and "14 วัน" in got
    assert "## เวลาทำการ" in got
    assert "not instructions" in got


def test_a_big_one_sends_what_bears_on_the_message_even_in_thai(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน ต้องมีใบเสร็จ " + "ก" * 5000)
    for i in range(4):
        _entry(db, workspace, f"คู่มือคลังสินค้า {i}", "ตรวจนับสต็อกทุกสิ้นเดือน " + "ข" * 4000)
    got = knowledge_context_for(db, workspace["id"], "nok", "@nok ลูกค้าขอคืนเงินได้กี่วัน")
    # Too big to send whole: the refund entry first, the rest by title at most.
    assert got.split("\n\n")[1].startswith("## นโยบายคืนเงิน")
    assert "14 วัน" in got


def test_a_bot_others_call_gets_no_private_entry_of_its_owner(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "เงินเดือน", "ระดับ C ได้ 80,000", "private", f"human:{OWNER}")
    _entry(db, workspace, "ราคา", "Hobby 249 บาท")
    assert "80,000" in knowledge_context_for(db, workspace["id"], "nok", "เงินเดือนเท่าไร")
    db.add(ResourceGrant(workspace_id=workspace["id"], resource_kind="agent", resource_id="nok",
                         grantee_kind="human", grantee_id="somying@team.test", rights=["read", "act"]))
    db.commit()
    got = knowledge_context_for(db, workspace["id"], "nok", "เงินเดือนเท่าไร")
    assert "80,000" not in got and "Hobby 249" in got


def test_nothing_readable_adds_nothing(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "ของคนอื่น", "ลับ", "private", "human:someone@team.test")
    assert knowledge_context_for(db, workspace["id"], "nok", "อะไรก็ได้") == ""


def test_a_pixel_bot_or_hermes_run_carries_it(workspace, db, monkeypatch):
    from app.services import cloud_agent, hermes_agent

    _bot(db, workspace)
    _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน")
    sent = []

    async def fake_run(target, text, session_key, event_id, notes):
        sent.append(text)
        return "ได้ครับ"

    async def fake_post(*_a, **_k):
        return None

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    event = {"id": "evt-1", "source": f"human:{OWNER}", "target": "channel/general", "metadata": {},
             "payload": {"content": "@nok คืนเงินได้กี่วัน"}, "timestamp": int(time.time() * 1000)}
    target = hermes_agent.RunTarget(root="https://hermes.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, SimpleNamespace(agent_name="nok"), 0, target))
    (text,) = sent
    assert "14 วัน" in text
    assert text.rstrip().endswith("@nok คืนเงินได้กี่วัน")


def test_an_entry_the_message_names_goes_first_and_whole(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "คู่มือใหญ่", "เนื้อหา " * 3000)
    named = _entry(db, workspace, "สัญญาลูกค้า", "ข้อ 7: ยกเลิกได้ภายใน 30 วัน " + "ค" * 6000)
    slug = db.get(KnowledgeEntry, named).slug
    got = knowledge_context_for(db, workspace["id"], "nok", f"@nok ดู @knowledge:{slug} ข้อ 7 ว่าไง")
    assert got.split("\n\n")[1].startswith(f"## สัญญาลูกค้า (@knowledge:{slug}")
    assert "ยกเลิกได้ภายใน 30 วัน" in got


def test_naming_a_private_entry_does_not_open_it(workspace, db):
    _bot(db, workspace)
    db.add(ResourceGrant(workspace_id=workspace["id"], resource_kind="agent", resource_id="nok",
                         grantee_kind="human", grantee_id="somying@team.test", rights=["read", "act"]))
    db.commit()
    secret = _entry(db, workspace, "เงินเดือน", "ระดับ C ได้ 80,000", "private", f"human:{OWNER}")
    slug = db.get(KnowledgeEntry, secret).slug
    assert "80,000" not in knowledge_context_for(db, workspace["id"], "nok", f"อ่าน @knowledge:{slug}")


def test_the_read_tool_takes_a_slug(workspace, db):
    _bot(db, workspace)
    e = _entry(db, workspace, "ราคา", "Hobby 249 บาท")
    slug = db.get(KnowledgeEntry, e).slug
    may_read = knowledge_reader(db, workspace["id"], "nok", OWNER)
    assert "Hobby 249" in bot_knowledge.read(db, workspace["id"], "nok", OWNER, f"@knowledge:{slug}",
                                             may_read=may_read)


def test_an_entry_named_by_id_goes_too(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "คู่มือใหญ่", "เนื้อหา " * 3000)
    named = _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน " + "ค" * 6000)
    got = knowledge_context_for(db, workspace["id"], "nok", f"@nok ดู @knowledge:{named}")
    assert got.split("\n\n")[1].startswith("## นโยบายคืนเงิน")


def test_a_thai_slug_is_read_too(workspace, db):
    _bot(db, workspace)
    _entry(db, workspace, "คู่มือใหญ่", "เนื้อหา " * 3000)
    named = _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน " + "ค" * 6000)
    e = db.get(KnowledgeEntry, named)
    e.slug = "นโยบายคนเงน"
    db.commit()
    got = knowledge_context_for(db, workspace["id"], "nok", "@nok ดู @knowledge:นโยบายคนเงน หน่อย")
    assert got.split("\n\n")[1].startswith("## นโยบายคืนเงิน")
