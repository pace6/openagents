"""A push names who sent it, so Pixel Team's iPhone shows their face (pixel-team #147)."""

from sqlalchemy.orm import sessionmaker

from app.models import Channel, User, WorkspaceMember
from app.services import apns_client, push
from app.services.fcm_client import PushAlert


def test_a_bot_is_named_with_its_picture(workspace, db):
    member = db.query(WorkspaceMember).filter_by(workspace_id=workspace["id"], agent_name="agent-alpha").one()
    member.display_name = "นก"
    member.avatar = "beam:abc123"
    db.commit()
    got = push.sender_fields(db, workspace["id"], "openagents:agent-alpha")
    assert got == {"sender_kind": "bot", "sender_id": "agent-alpha", "sender_name": "นก", "sender_picture": "beam:abc123"}


def test_a_person_in_a_room(workspace, db):
    db.add(User(email="somying@example.com", display_name="สมหญิง", avatar_url="https://lh3.googleusercontent.com/a/x"))
    channel = db.query(Channel).filter_by(workspace_id=workspace["id"], name=workspace["channel"]["name"]).one()
    channel.title = "ยอดขาย"
    db.commit()
    got = push.sender_fields(db, workspace["id"], "human:somying@example.com", None, channel.name)
    assert got == {
        "sender_kind": "person",
        "sender_id": "somying@example.com",
        "sender_name": "สมหญิง",
        "sender_picture": "https://lh3.googleusercontent.com/a/x",
        "room_title": "ยอดขาย",
    }


def test_a_photo_too_big_for_a_push_is_none_and_a_dm_has_no_room(workspace, db):
    db.add(User(email="manop@example.com", display_name=None, avatar_url="data:image/jpeg;base64," + "A" * 5000))
    db.commit()
    got = push.sender_fields(db, workspace["id"], "human:manop@example.com", None, "dm:human:a@example.com,human:manop@example.com")
    assert got == {"sender_kind": "person", "sender_id": "manop@example.com", "sender_name": "manop", "sender_picture": "none"}


def test_the_system_names_no_one(workspace, db):
    assert push.sender_fields(db, workspace["id"], "system:routine") == {}


def test_only_a_push_with_a_sender_is_mutable():
    alert = PushAlert(title="นก", body="เสร็จแล้ว", thread_id="session-1")
    named = apns_client.build_payload(alert, {"sender_kind": "bot", "sender_id": "nok"})
    assert named["aps"]["mutable-content"] == 1
    assert named["body"]["sender_id"] == "nok"
    assert "mutable-content" not in apns_client.build_payload(alert, {"reason": "chat"})["aps"]


def test_a_bots_reply_in_a_room_carries_its_sender(client, workspace, db, monkeypatch):
    email = "owner@example.com"
    channel = workspace["channel"]["name"]
    headers = {"X-Workspace-Token": workspace["token"]}
    assert client.post("/v1/devices/register", json={
        "network": workspace["id"], "fcm_token": "T1", "device_type": "ios", "user_email": email,
        "prefs": {"allMessages": True, "taskCompletions": True, "mentions": True},
    }, headers=headers).status_code == 200
    assert client.post("/v1/events", json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": f"human:{email}",
        "target": f"channel/{channel}", "payload": {"content": "hello", "message_type": "chat", "sender_id": email},
    }, headers=headers).status_code == 200

    sent = []
    monkeypatch.setattr(push, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(push, "send_to_devices", lambda devices, alert, data, db=None: sent.append(data) or [])
    push.fanout_for_event(workspace["id"], {
        "id": "agent-reply", "type": "workspace.message.posted", "source": "openagents:agent-alpha",
        "target": f"channel/{channel}", "payload": {"content": "Done", "message_type": "chat"}, "metadata": {},
    })
    assert len(sent) == 1
    assert sent[0]["sender_kind"] == "bot" and sent[0]["sender_id"] == "agent-alpha"
