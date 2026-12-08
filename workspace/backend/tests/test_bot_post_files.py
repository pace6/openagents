"""Bots over MCP post pictures and files with their message (Pixel Team #66)."""

import base64
import io
import uuid

import pytest
from sqlalchemy import select

from app.models import Channel, ChannelHumanMember, ChannelMember, EventRecord, FileRecord
from app.services import message_attachments
from tests.test_bot_files import SOMEONE, _file, _said, _setup_files
from tests.test_grokbot import (  # noqa: F401  (the autouse fixtures apply here too)
    OWNER, _call, quiet_side_effects, session_secret,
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


@pytest.mark.smoke
def test_a_bot_posts_its_own_photo_with_its_reply_as_a_person_attaches_one(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    missing_id = str(uuid.uuid4())
    hidden, missing = (
        _call(client, key, "workspace_post_reply", {"reference": ref, "text": "x", "files": [file_id]})
        for file_id in (ids["board"], missing_id)
    )
    assert hidden["isError"] is True and missing["isError"] is True
    assert _said(hidden).replace(ids["board"], "ID") == _said(missing).replace(missing_id, "ID")
    assert "Raise in March" not in str(hidden) and "board" not in _said(hidden)
    assert _posts(db) == []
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


def test_every_mcp_bot_has_files_on_both_post_tools():
    from app.services import dots_agent
    from app.services import grokbot_agent as grok
    for tools in (grok._TOOLS, dots_agent._TOOLS):
        for name in ("workspace_post_reply", "workspace_post_message"):
            schema = next(t for t in tools if t["name"] == name)["inputSchema"]
            assert schema["properties"]["files"]["type"] == "array" and "text" not in schema["required"], name
    for instructions in (grok._INSTRUCTIONS, dots_agent._INSTRUCTIONS):
        assert "picture or a file with a post" in instructions
