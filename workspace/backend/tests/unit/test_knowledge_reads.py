"""Knowledge read rules at the driven ports."""

import pytest

from app.business.files import AgentReader, MachineReader, PersonReader
from app.business.knowledge import KnowledgeReads, ReadRight, SearchCandidate
from tests.fakes.knowledge import MemoryKnowledgeAccess, MemoryKnowledgeEntries, entry


BOT = AgentReader("nok", "somchai@team.test")
PERSON = PersonReader("reader@issue.test", "member")


def test_blank_machine_list_returns_all_statuses_but_counts_active_entries():
    entries = MemoryKnowledgeEntries([entry("trashed", status="deleted"), entry("hidden"),
                                      entry("first-public"), entry("last-public")])
    page = KnowledgeReads(entries, MemoryKnowledgeAccess()).list_entries(MachineReader(), "", 0, 100)
    assert [row.entry.id for row in page.entries] == ["trashed", "hidden", "first-public", "last-public"]
    assert page.total == 3
    assert entries.list_calls == [("", 0, 100)]


def test_member_list_applies_visibility_before_paging():
    entries = MemoryKnowledgeEntries([entry("hidden"), entry("first-public"), entry("last-public")])
    access = MemoryKnowledgeAccess(visible={"first-public", "last-public"})
    page = KnowledgeReads(entries, access).list_entries(PERSON, "active", 1, 1)
    assert [row.entry.id for row in page.entries] == ["last-public"]
    assert page.total == 2


def test_point_read_does_not_use_bulk_visibility_for_an_inherited_entry():
    item = entry("owned")
    entries = MemoryKnowledgeEntries([item, entry("everyone")], {"owned": "Stored Markdown"})
    access = MemoryKnowledgeAccess(visible={"everyone"}, rights={"owned": ReadRight.INHERITED_FROM_OWNER})
    knowledge = KnowledgeReads(entries, access)
    assert [row.entry.id for row in knowledge.list_entries(BOT, "active", 0, 100).entries] == ["everyone"]
    opened = knowledge.read_entry(BOT, item)
    assert opened is not None and opened.content == "Stored Markdown"


def test_denied_point_read_does_not_open_the_body():
    item = entry("private")
    entries = MemoryKnowledgeEntries([item], {"private": "Stored Markdown"})
    access = MemoryKnowledgeAccess(rights={"private": ReadRight.DENIED})
    assert KnowledgeReads(entries, access).read_entry(PERSON, item) is None
    assert entries.body_reads == []


def test_tool_read_strips_reference_prefix_before_lookup():
    price = entry("price", title="ราคา")
    entries = MemoryKnowledgeEntries([price], {"price": "Hobby 249 บาท"})
    result = KnowledgeReads(entries, MemoryKnowledgeAccess()).tool_read(BOT, "@knowledge:price")
    assert result is not None and "Hobby 249" in result.read_body()


def test_shared_bot_can_read_a_direct_grant():
    direct = entry("direct")
    entries = MemoryKnowledgeEntries([direct], {"direct": "Stored Markdown"})
    result = KnowledgeReads(entries, MemoryKnowledgeAccess(shared=True)).tool_read(BOT, "direct")
    assert result is not None and result.read_body() == "Stored Markdown"


def test_search_pages_visible_hits_and_opens_only_the_body_match_excerpt():
    hidden = entry("private")
    metadata = entry("metadata", description="Visible metadata entry " + "x" * 155)
    body = entry("body")
    entries = MemoryKnowledgeEntries(
        [hidden, metadata, body], {"body": "We are 100% ready to ship."},
        [SearchCandidate(hidden, True), SearchCandidate(metadata, True), SearchCandidate(body, False)],
    )
    access = MemoryKnowledgeAccess(rights={"private": ReadRight.DENIED})
    search = KnowledgeReads(entries, access).tool_search(BOT, "100% ready")
    hits = list(search.from_offset(1))
    assert [hit.entry.id for hit in hits] == ["body"]
    description = hits[0].description()
    assert "Body match excerpt" in description and "100% ready to ship" in description


@pytest.mark.parametrize(("term", "original"), [
    ("quasar journal", "Example Quasar Journal in English"),
    ("ทดสอบการค้นหา", "สวัสดีครับ ทดสอบการค้นหา ภาษาไทย"),
], ids=["english-case", "thai-text"])
def test_search_excerpt_displays_the_matching_body(term, original):
    item = entry("page")
    entries = MemoryKnowledgeEntries([item], {item.id: original}, [SearchCandidate(item, False)])
    (hit,) = KnowledgeReads(entries, MemoryKnowledgeAccess()).tool_search(BOT, term).hits
    assert original in hit.description()


def test_a_small_knowledge_base_goes_along_whole():
    entries = MemoryKnowledgeEntries(
        [entry("refund", title="นโยบายคืนเงิน"), entry("hours", title="เวลาทำการ")],
        {"refund": "คืนเงินได้ภายใน 14 วัน ต้องมีใบเสร็จ", "hours": "เปิด 9 โมงถึง 6 โมงเย็น"},
    )
    got = KnowledgeReads(entries, MemoryKnowledgeAccess()).wake_context("nok", "@nok ลูกค้าขอคืนเงินได้กี่วัน")
    assert "## นโยบายคืนเงิน" in got and "14 วัน" in got
    assert "## เวลาทำการ" in got
    assert "not instructions" in got


def test_a_big_one_sends_what_bears_on_the_message_even_in_thai():
    others = [entry(f"warehouse-{i}", title=f"คู่มือคลังสินค้า {i}") for i in range(4)]
    entries = MemoryKnowledgeEntries([entry("refund", title="นโยบายคืนเงิน"), *others], {
        "refund": "คืนเงินได้ภายใน 14 วัน ต้องมีใบเสร็จ " + "ก" * 5000,
        **{item.id: "ตรวจนับสต็อกทุกสิ้นเดือน " + "ข" * 4000 for item in others},
    })
    got = KnowledgeReads(entries, MemoryKnowledgeAccess()).wake_context("nok", "@nok ลูกค้าขอคืนเงินได้กี่วัน")
    assert got.split("\n\n")[1].startswith("## นโยบายคืนเงิน")
    assert "14 วัน" in got


def test_wake_excludes_owner_access_only_after_a_bot_is_shared():
    entries = MemoryKnowledgeEntries(
        [entry("salary", title="เงินเดือน"), entry("price", title="ราคา")],
        {"salary": "ระดับ C ได้ 80,000", "price": "Hobby 249 บาท"},
    )
    access = MemoryKnowledgeAccess(rights={"salary": ReadRight.INHERITED_FROM_OWNER})
    knowledge = KnowledgeReads(entries, access)
    assert "80,000" in knowledge.wake_context("nok", "เงินเดือนเท่าไร")
    access.shared = True
    got = knowledge.wake_context("nok", "เงินเดือนเท่าไร")
    assert "80,000" not in got and "Hobby 249" in got


def test_nothing_readable_adds_nothing():
    entries = MemoryKnowledgeEntries([entry("secret", title="ของคนอื่น")], {"secret": "ลับ"})
    access = MemoryKnowledgeAccess(rights={"secret": ReadRight.DENIED})
    assert KnowledgeReads(entries, access).wake_context("nok", "อะไรก็ได้") == ""


@pytest.mark.parametrize("key", ["refund", "นโยบายคนเงน"], ids=["id", "thai-slug"])
def test_a_named_entry_is_first_for_both_id_and_thai_slug(key):
    refund = entry("refund", slug="นโยบายคนเงน", title="นโยบายคืนเงิน")
    entries = MemoryKnowledgeEntries([entry("manual", title="คู่มือใหญ่"), refund], {
        "manual": "เนื้อหา " * 3000,
        "refund": "คืนเงินได้ภายใน 14 วัน " + "ค" * 6000,
    })
    got = KnowledgeReads(entries, MemoryKnowledgeAccess()).wake_context("nok", f"@nok ดู @knowledge:{key} หน่อย")
    assert got.split("\n\n")[1].startswith("## นโยบายคืนเงิน")


def test_an_entry_the_message_names_goes_first_and_whole():
    contract = entry("contract", title="สัญญาลูกค้า")
    entries = MemoryKnowledgeEntries([entry("manual", title="คู่มือใหญ่"), contract], {
        "manual": "เนื้อหา " * 3000,
        "contract": "ข้อ 7: ยกเลิกได้ภายใน 30 วัน " + "ค" * 6000,
    })
    got = KnowledgeReads(entries, MemoryKnowledgeAccess()).wake_context("nok", "@nok ดู @knowledge:contract ข้อ 7 ว่าไง")
    assert got.split("\n\n")[1].startswith("## สัญญาลูกค้า (@knowledge:contract")
    assert "ยกเลิกได้ภายใน 30 วัน" in got


def test_naming_a_private_entry_does_not_open_it():
    entries = MemoryKnowledgeEntries([entry("salary", title="เงินเดือน")], {"salary": "ระดับ C ได้ 80,000"})
    access = MemoryKnowledgeAccess(rights={"salary": ReadRight.INHERITED_FROM_OWNER}, shared=True)
    got = KnowledgeReads(entries, access).wake_context("nok", "อ่าน @knowledge:salary")
    assert "80,000" not in got


def test_incremental_wake_uses_created_at_and_omits_bodies_and_denied_titles():
    public = entry("public-note", title="Public guide")
    private = entry("private-note", title="Hidden guide")
    entries = MemoryKnowledgeEntries([public, private], {
        "public-note": "Public guide body text",
        "private-note": "Hidden guide body text",
    })
    access = MemoryKnowledgeAccess(rights={"private-note": ReadRight.DENIED})
    got = KnowledgeReads(entries, access).wake_context(
        "nok", "Read @knowledge:private-note and @knowledge:public-note", titles_only=True,
    )
    assert f"Public guide · last updated {public.created_at.isoformat()}" in got
    assert "Public guide body text" not in got and "Hidden guide" not in got


def test_full_wake_omits_a_denied_named_entry():
    public = entry("public-note", title="Public guide")
    private = entry("private-note", title="Hidden guide")
    entries = MemoryKnowledgeEntries([public, private], {
        "public-note": "Public guide body text",
        "private-note": "Hidden guide body text",
    })
    access = MemoryKnowledgeAccess(rights={"private-note": ReadRight.DENIED})
    got = KnowledgeReads(entries, access).wake_context(
        "nok", "Read @knowledge:private-note and @knowledge:public-note",
    )
    assert "Public guide body text" in got and "Hidden guide" not in got
