"""A notification shows a message's markdown as plain text (pixel-team #150)."""

from app.services.push import _build_alert, plain_text


def test_a_bots_markdown_answer_reads_as_plain_text():
    text = (
        "กติกาที่ใช้อยู่คือ:\n\n"
        "- **คนอัปโหลด:** ไฟล์ไปอยู่ที่ `people/<อีเมล>`\n"
        "* ดู [หน้านี้](https://example.com) ~~เก่า~~ *ใหม่*\n"
        "## หัวข้อ\n"
        "> อ้างถึง\n"
        "```python\nx = 2 * 3\n```"
    )
    assert plain_text(text) == (
        "กติกาที่ใช้อยู่คือ:\n"
        "• คนอัปโหลด: ไฟล์ไปอยู่ที่ people/<อีเมล>\n"
        "• ดู หน้านี้ เก่า ใหม่\n"
        "หัวข้อ\n"
        "อ้างถึง\n"
        "x = 2 * 3"
    )


def test_plain_words_are_left_alone():
    assert plain_text("2*3 = 6 and snake_case stays, 5 * 4 too") == "2*3 = 6 and snake_case stays, 5 * 4 too"
    assert plain_text("") == ""


def test_the_alert_body_is_plain_and_cut_after():
    event = {
        "source": "openagents:ice",
        "target": "channel/dm:x",
        "payload": {"content": "**" + "ก" * 300 + "**"},
    }
    alert = _build_alert(event, "chat", "ไอซ์")
    assert not alert.body.startswith("*")
    assert len(alert.body) == 238 and alert.body.endswith("…")
