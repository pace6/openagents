# -*- coding: utf-8 -*-
"""Pictures and web pages of one chat (Pixel Team #101)."""
from app.models import EventRecord
from app.services import shared_in_chat
from app.services.shared_in_chat import links_in

from tests.test_visibility import _bearer, _create_thread, _tok, no_push, people  # noqa: F401


def _say(db, ws, n, target, content="", source="human:adam@acme.test", meta=None, at=None, **payload):
    db.add(EventRecord(id=f"m{n}", network_id=ws["id"], type="workspace.message.posted", source=source, target=target,
                       payload={"content": content, **payload}, metadata_=meta or {}, timestamp=at or 1000 + n))
    db.commit()


def _get(client, ws, who="mia", **query):
    q = "&".join(f"{k}={v}" for k, v in query.items())
    return client.get(f"/v1/shared-in-chat?network={ws['id']}&{q}", headers=_bearer(who, ws))


def test_links_in_thai_text():
    assert links_in("ดูที่ https://a.com/x?y=1ด้วยนะ และ (https://b.com/c_(d)) https://a.com/x?y=1") == [
        "https://a.com/x?y=1", "https://b.com/c_(d)"]
    assert links_in("[หน้า](https://a.com/p) `https://code.com` ```\nhttps://code2.com\n```") == ["https://a.com/p"]
    assert links_in("https://th.wikipedia.org/wiki/ไทย, http:// ftp://x.com") == ["https://th.wikipedia.org/wiki/ไทย"]
    assert links_in(None) == []


def test_a_room_newest_first_with_its_messages(client, workspace, people, db):
    _create_thread(client, workspace, name="sales", by="adam", visibility="public")
    pic = {"fileId": "f1", "filename": "a.jpg", "contentType": "image/jpeg"}
    _say(db, workspace, 1, "channel/sales", attachments=[pic, {"file_id": "f2", "content_type": "application/pdf"}])
    _say(db, workspace, 2, "channel/sales", "https://a.com and https://b.com", meta={"link_preview": {"title": "A", "site_name": "a.com", "image": None}})
    _say(db, workspace, 3, "channel/sales", "https://gone.com", meta={"recalled": True})
    _say(db, workspace, 4, "channel/sales", "https://thinking.com", message_type="thinking")
    _say(db, workspace, 5, "channel/other", "https://elsewhere.com")
    got = _get(client, workspace, kind="picture", channel="sales").json()["data"]
    assert [(i["file_id"], i["message_id"]) for i in got["items"]] == [("f1", "m1")] and got["next"] is None
    got = _get(client, workspace, kind="web", channel="sales").json()["data"]["items"]
    assert [(i["url"], i["title"], i["message_id"]) for i in got] == [("https://a.com", "A", "m2"), ("https://b.com", None, "m2")]


def test_only_what_the_caller_may_read(client, workspace, people, db):
    _create_thread(client, workspace, name="his", by="adam")
    _say(db, workspace, 1, "channel/his", "https://secret.com")
    assert _get(client, workspace, kind="web", channel="his").status_code == 404
    assert _get(client, workspace, "adam", kind="web", channel="his").status_code == 200
    _say(db, workspace, 2, "human:mia@acme.test", "https://ours.com")
    _say(db, workspace, 3, "human:vic@acme.test", "https://theirs.com")
    got = _get(client, workspace, kind="web", person="adam@acme.test").json()["data"]["items"]
    assert [i["url"] for i in got] == ["https://ours.com"]
    assert _get(client, workspace, kind="web", person="vic@acme.test").json()["data"]["items"] == []
    for bad in ({"kind": "web"}, {"kind": "x", "channel": "his"}, {"kind": "web", "channel": "his", "person": "a"}):
        assert _get(client, workspace, "adam", **bad).status_code == 400
    r = client.get(f"/v1/shared-in-chat?network={workspace['id']}&kind=web&channel=his", headers=_tok(workspace))
    assert r.status_code == 403


def test_a_chat_with_a_bot(client, workspace, people, db):
    # Pixel Team #152: the phone's ในแชทนี้ in a chat with a bot asks for person=openagents:<name>.
    _say(db, workspace, 1, "openagents:nok", "https://mine-to-nok.com", source="human:mia@acme.test")
    _say(db, workspace, 2, "human:mia@acme.test", "https://from-nok.com", source="openagents:nok")
    _say(db, workspace, 3, "openagents:nok", "https://adams-to-nok.com", source="human:adam@acme.test")
    got = _get(client, workspace, kind="web", person="openagents:nok").json()["data"]["items"]
    assert [i["url"] for i in got] == ["https://from-nok.com", "https://mine-to-nok.com"]
    assert _get(client, workspace, kind="web", person="human:nok").json()["data"]["items"] == []


def test_pages_do_not_lose_or_repeat(client, workspace, people, db, monkeypatch):
    monkeypatch.setattr(shared_in_chat, "BATCH", 3)
    _create_thread(client, workspace, name="sales", by="adam", visibility="public")
    for n in range(1, 12):
        _say(db, workspace, f"{n:02d}", "channel/sales", f"https://x.com/{n}", at=5000 if n < 9 else 5000 + n)
    seen, before = [], None
    while True:
        q = {"kind": "web", "channel": "sales", "limit": 4, **({"before": before} if before else {})}
        got = _get(client, workspace, **q).json()["data"]
        seen += [i["url"].rsplit("/", 1)[1] for i in got["items"]]
        before = got["next"]
        if not before:
            break
    assert seen == [str(n) for n in range(11, 0, -1)]
