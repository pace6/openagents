"""A file sent in a chat goes to chat/<room or chat>/<day>/ (pixel-team #151)."""
from datetime import datetime, timezone

from app.infrastructure.postgres.file_bridges import follow_room_folder
from app.models import Channel, FileRecord, WorkspaceCollaborator
from app.services import chat_files
from app.services.access_model import Principal
from app.services.chat_files import day


def _room(db, ws, name, title):
    db.add(Channel(workspace_id=ws["id"], name=name, title=title, visibility="public", status="active"))
    db.commit()


def _person(db, ws, email, name):
    db.add(WorkspaceCollaborator(workspace_id=ws["id"], email=email, display_name=name))
    db.commit()


def _send(client, db, ws, monkeypatch, tmp_path, name, email="maya@example.com", **data):
    from app.storage import LocalFileStore
    monkeypatch.setattr("app.storage.get_file_store", lambda: LocalFileStore(str(tmp_path)))
    monkeypatch.setattr("app.routers.files._viewer_for",
                        lambda *a: Principal("human", email=email, workspace_id=ws["id"]))
    r = client.post("/v1/files", headers={"X-Workspace-Token": ws["token"]},
                    data={"network": ws["id"], **data}, files={"file": (name, b"x", "text/plain")})
    assert r.status_code == 200, r.text
    return r.json()["data"]["filename"]


def test_the_day_is_bangkoks():
    assert day(datetime(2026, 12, 6, 18, 30, tzinfo=timezone.utc)) == "2026-12-07"
    assert day(datetime(2026, 12, 6, 16, 59, tzinfo=timezone.utc)) == "2026-12-06"


def test_a_file_sent_in_a_room_goes_to_its_folder_for_the_day(client, db, workspace, monkeypatch, tmp_path):
    _room(db, workspace, "r1", "ทีมแอป")
    first = _send(client, db, workspace, monkeypatch, tmp_path, "สเปก งานใหม่.pdf", channel_name="r1")
    again = _send(client, db, workspace, monkeypatch, tmp_path, "สเปก งานใหม่.pdf", channel_name="r1")
    assert first == f"chat/ทีมแอป/{day()}/สเปก งานใหม่.pdf"
    assert again == f"chat/ทีมแอป/{day()}/สเปก งานใหม่ (2).pdf"


def test_two_rooms_with_one_title_get_two_folders(client, db, workspace, monkeypatch, tmp_path):
    _room(db, workspace, "r1", "ประชุม")
    _room(db, workspace, "r2", "ประชุม")
    assert _send(client, db, workspace, monkeypatch, tmp_path, "a.txt", channel_name="r1").startswith("chat/ประชุม/")
    assert _send(client, db, workspace, monkeypatch, tmp_path, "b.txt", channel_name="r2").startswith("chat/ประชุม (2)/")
    assert _send(client, db, workspace, monkeypatch, tmp_path, "c.txt", channel_name="r1").startswith("chat/ประชุม/")


def test_a_renamed_room_takes_its_folder_along(client, db, workspace, monkeypatch, tmp_path):
    _room(db, workspace, "r1", "ห้องใหม่")
    path = _send(client, db, workspace, monkeypatch, tmp_path, "a.txt", channel_name="r1")
    room = db.query(Channel).filter_by(workspace_id=workspace["id"], name="r1").one()
    room.title = "งาน/ลูกค้า"
    follow_room_folder(db, workspace["id"], "r1")
    db.commit()
    record = db.query(FileRecord).filter_by(workspace_id=workspace["id"]).one()
    assert path.startswith("chat/ห้องใหม่/")
    assert record.filename == f"chat/งาน-ลูกค้า/{day()}/a.txt"
    assert _send(client, db, workspace, monkeypatch, tmp_path, "b.txt", channel_name="r1").startswith("chat/งาน-ลูกค้า/")


def test_a_one_to_one_chats_file_goes_to_the_folder_both_sides_share(client, db, workspace, monkeypatch, tmp_path):
    _person(db, workspace, "maya@example.com", "มายา")
    _person(db, workspace, "bee@example.com", "บี")
    mine = _send(client, db, workspace, monkeypatch, tmp_path, "a.png", dm_with="bee@example.com")
    theirs = _send(client, db, workspace, monkeypatch, tmp_path, "b.png", email="bee@example.com",
                   dm_with="human:maya@example.com")
    assert mine == f"chat/บี กับ มายา/{day()}/a.png"
    assert theirs == f"chat/บี กับ มายา/{day()}/b.png"


def test_someone_not_in_the_team_is_no_chat(client, db, workspace, monkeypatch, tmp_path):
    path = _send(client, db, workspace, monkeypatch, tmp_path, "a.png", dm_with="stranger@example.com")
    assert path == f"people/maya@example.com/{day()}/a.png"


def test_a_file_from_no_chat_goes_to_the_senders_folder_for_the_day(client, db, workspace, monkeypatch, tmp_path):
    assert _send(client, db, workspace, monkeypatch, tmp_path, "a.png") == f"people/maya@example.com/{day()}/a.png"


def test_a_bot_files_into_the_room_or_the_chat_it_was_asked_in(db, workspace):
    from app.models import WorkspaceMember
    from app.services.personal_files import default_file_folder
    _room(db, workspace, "r1", "ทีมแอป")
    _person(db, workspace, "maya@example.com", "มายา")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="ice", display_name="ไอซ์"))
    db.commit()
    bot = Principal("agent", agent_name="ice", owner_email="owner@example.com", workspace_id=workspace["id"])
    assert default_file_folder(db, workspace["id"], bot, "r1") == f"chat/ทีมแอป/{day()}"
    assert default_file_folder(db, workspace["id"], bot, None, "human:maya@example.com") == f"chat/มายา กับ ไอซ์/{day()}"
    assert default_file_folder(db, workspace["id"], bot) == f"people/owner@example.com/{day()}"
