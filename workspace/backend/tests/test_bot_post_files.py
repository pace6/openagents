"""Bots over MCP post pictures and files with their message (Pixel Team #66)."""

import base64
import io
import uuid

from sqlalchemy import select

from app.config import config
from app.models import Channel, ChannelHumanMember, ChannelMember, EventRecord, FileRecord
from app.services import message_attachments
from tests.test_bot_files import SOMEONE, _file, _said, _setup_files
from tests.test_grokbot import (  # noqa: F401  (the autouse fixtures apply here too)
    OWNER, _call, _mcp, quiet_side_effects, session_secret,
)

# The keys of an attachment as the web's composer stores it (use-chat-send.ts).
WEB_SHAPE = {"fileId", "filename", "contentType", "url"}


def _room(db, ws, name="general", visibility="public", bots=("grok",), people=()):
    channel = db.execute(select(Channel).where(Channel.workspace_id == ws["id"], Channel.name == name)).scalar_one_or_none()
    if channel is None:
        channel = Channel(workspace_id=ws["id"], name=name, title=name.title(), status="active")
        db.add(channel)
    channel.visibility = visibility
    db.flush()
    db.query(ChannelMember).filter(ChannelMember.channel_id == channel.id).delete()
    for bot in bots:
        db.add(ChannelMember(channel_id=channel.id, agent_name=bot))
    for email in people:
        db.add(ChannelHumanMember(channel_id=channel.id, user_email=email))
    db.commit()
    return channel


def _posts(db, target="channel/general"):
    db.expire_all()
    return db.execute(select(EventRecord).where(
        EventRecord.source == "openagents:grok", EventRecord.target == target,
        EventRecord.type == "workspace.message.posted",
    ).order_by(EventRecord.timestamp)).scalars().all()


def _png() -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), (20, 120, 200)).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def test_a_bot_posts_its_own_photo_with_its_reply_as_a_person_attaches_one(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    saved = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "profile.png", "base64": _png()})
    assert saved["isError"] is False, saved
    photo = db.execute(select(FileRecord).where(FileRecord.owner == "openagents:grok")).scalar_one()

    posted = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "The profile.", "files": [photo.id]})
    assert posted["isError"] is False and "with 1 file" in _said(posted), posted
    (msg,) = _posts(db)
    assert msg.payload["content"] == "The profile."
    (attached,) = msg.payload["attachments"]
    assert set(attached) == WEB_SHAPE
    assert attached == {"fileId": photo.id, "filename": photo.filename, "contentType": "image/png",
                        "url": f"/v1/files/{photo.id}"}
    # A bot this message wakes is given the file as for a person's message.
    event = {"source": msg.source, "target": msg.target, "payload": msg.payload, "timestamp": msg.timestamp}
    assert [r.id for r, _ in message_attachments.readable_attachments(db, workspace["id"], event)] == [photo.id]


def test_a_bot_attaches_a_file_its_owner_may_read_by_path_or_id(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    # Somebody else's public file, by its path, in a new post.
    posted = _call(client, key, "workspace_post_message",
                   {"bot": "grok", "room": "general", "text": "Q3, as asked.", "files": ["Reports/q3.md"]})
    assert posted["isError"] is False, posted
    assert [a["fileId"] for a in _posts(db)[-1].payload["attachments"]] == [ids["q3"]]
    # The owner's private file goes into a private room whose people may all open it...
    _room(db, workspace, name="founders", visibility="private", people=(OWNER,))
    ok = _call(client, key, "workspace_post_message",
               {"bot": "grok", "room": "founders", "text": "Bands.", "files": [ids["salary"]]})
    assert ok["isError"] is False, ok
    assert [a["fileId"] for a in _posts(db, "channel/founders")[-1].payload["attachments"]] == [ids["salary"]]


def test_a_file_seen_by_fewer_people_than_the_room_is_refused(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    # The web attaches only a file it puts into the room then, so it never shows a room a narrower file.
    public = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "Bands.", "files": [ids["salary"]]})
    assert public["isError"] is True and "salary.md is not public" in _said(public)
    _room(db, workspace, name="team", visibility="private", people=(OWNER, "teammate@pace6.tech"))
    private = _call(client, key, "workspace_post_message",
                    {"bot": "grok", "room": "team", "text": "Bands.", "files": [ids["salary"]]})
    assert private["isError"] is True and "1 of its people could not open it" in _said(private)
    assert _posts(db) == [] and _posts(db, "channel/team") == []


def test_a_file_the_owner_may_not_read_is_answered_as_one_that_is_not_there(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    hidden = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "x", "files": [ids["board"]]})
    missing_id = str(uuid.uuid4())
    missing = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "x", "files": [missing_id]})
    assert hidden["isError"] is True and missing["isError"] is True
    assert _said(hidden).replace(ids["board"], "ID") == _said(missing).replace(missing_id, "ID")
    assert "Raise in March" not in str(hidden) and "board" not in _said(hidden)
    assert _posts(db) == []


def test_files_go_only_into_a_room_the_bot_is_in(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    # The wake's room has no grok in it.
    _room(db, workspace, bots=())
    reply = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "x", "files": [ids["q3"]]})
    assert reply["isError"] is True and "not in this room" in _said(reply)
    _room(db, workspace, name="secret", bots=())
    post = _call(client, key, "workspace_post_message",
                 {"bot": "grok", "room": "secret", "text": "x", "files": [ids["q3"]]})
    assert post["isError"] is True and "not in a room" in _said(post)
    assert _posts(db) == [] and _posts(db, "channel/secret") == []


def test_a_file_over_the_webs_size_limit_is_refused(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    big = _file(db, workspace, "Reports/big.md", "x" * 2048, SOMEONE)
    monkeypatch.setattr(config, "MAX_FILE_SIZE", 1024)
    refused = _call(client, key, "workspace_post_reply", {"reference": ref, "text": "x", "files": [big]})
    assert refused["isError"] is True and "File too large" in _said(refused)
    assert _posts(db) == []


def test_a_message_of_files_alone_carries_their_names_as_the_web_does(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    posted = _call(client, key, "workspace_post_reply", {"reference": ref, "files": [ids["q3"], "Reports/q3.md"]})
    assert posted["isError"] is False, posted
    (msg,) = _posts(db)
    # The same file named twice goes once; the text is the names, which the web and the app hide.
    assert msg.payload["content"] == "Reports/q3.md" and len(msg.payload["attachments"]) == 1
    nothing = _call(client, key, "workspace_post_reply", {"reference": ref, "text": " ", "files": []})
    assert nothing["isError"] is True and "Nothing to post" in _said(nothing)
    bad = _call(client, key, "workspace_post_reply", {"reference": ref, "files": "Reports/q3.md"})
    assert bad["isError"] is True and len(_posts(db)) == 1


def test_every_mcp_bot_has_files_on_both_post_tools():
    from app.services import dots_agent
    from app.services import grokbot_agent as grok
    for tools in (grok._TOOLS, dots_agent._TOOLS):
        for name in ("workspace_post_reply", "workspace_post_message"):
            schema = next(t for t in tools if t["name"] == name)["inputSchema"]
            assert schema["properties"]["files"]["type"] == "array" and "text" not in schema["required"], name
    for instructions in (grok._INSTRUCTIONS, dots_agent._INSTRUCTIONS):
        assert "picture or a file with a post" in instructions


def test_the_grok_server_lists_files_on_its_post_reply(client, workspace, db, monkeypatch):
    _, _, key = _setup_files(client, workspace, db, monkeypatch)
    tools = _mcp(client, key, "tools/list").json()["result"]["tools"]
    assert "files" in next(t for t in tools if t["name"] == "workspace_post_reply")["inputSchema"]["properties"]
