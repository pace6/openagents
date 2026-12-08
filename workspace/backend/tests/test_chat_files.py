"""File placement adapter checks for chat and personal folders."""

from app.business.files import AgentReader, PersonReader
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFilePlacement
from app.models import Channel, EventRecord, FileRecord, Workspace, WorkspaceCollaborator, WorkspaceMember
from app.services.chat_files import day

from app.services.access_model import Principal


def test_file_placement_folder_uses_room_chat_requester_and_owner_in_scope(db):
    """FilePlacement.folder materializes distinct room folders and reads only scoped chat facts."""
    workspace = Workspace(name="File placement")
    foreign = Workspace(name="Foreign placement")
    db.add_all([workspace, foreign])
    db.flush()
    ws = workspace.id
    for room, title in (("r1", "ทีมแอป"), ("r2", "ประชุม"), ("r3", "ประชุม"), ("renamed", "งาน/ลูกค้า")):
        db.add(Channel(workspace_id=ws, name=room, title=title, visibility="public", status="active"))
    db.add_all([
        WorkspaceCollaborator(workspace_id=ws, email="maya@example.com", display_name="มายา"),
        WorkspaceCollaborator(workspace_id=ws, email="bee@example.com", display_name="บี"),
        WorkspaceCollaborator(workspace_id=foreign.id, email="stranger@example.com", display_name="Stranger"),
        WorkspaceMember(workspace_id=ws, agent_name="ice", display_name="ไอซ์"),
        EventRecord(id="request-file", network_id=ws, type="workspace.message.posted",
                    source="human:sifan@example.com", target="channel/general", timestamp=100,
                    payload={"content": "Make a report"}, metadata_={"target_agents": ["writer"]}),
        EventRecord(id="foreign-request", network_id=foreign.id, type="workspace.message.posted",
                    source="human:foreign@example.com", target="channel/general", timestamp=200,
                    payload={"content": "Make a report"}, metadata_={"target_agents": ["writer"]}),
    ])
    db.flush()
    today = day()
    maya = PersonReader("maya@example.com", "member")
    bee = PersonReader("bee@example.com", "member")
    ice = AgentReader("ice", "owner@example.com")
    writer = AgentReader("writer", "maya@example.com")
    placement = PostgresFilePlacement()
    with open_read_scope(db, ws):
        first = placement.folder(maya, "r2", None)
        assert first == f"chat/ประชุม/{today}"
        db.add(FileRecord(workspace_id=ws, filename=f"{first}/a.txt", content_type="text/plain", size=1,
                          storage_key="r2-file", uploaded_by="human:maya@example.com", channel_name="r2"))
        db.flush()
        for reader, room, other, expected in (
            (maya, "r1", None, "chat/ทีมแอป"),
            (maya, "r3", None, "chat/ประชุม (2)"),
            (maya, "r2", None, "chat/ประชุม"),
            (maya, "renamed", None, "chat/งาน-ลูกค้า"),
            (maya, None, "bee@example.com", "chat/บี กับ มายา"),
            (bee, None, "human:maya@example.com", "chat/บี กับ มายา"),
            (maya, None, "stranger@example.com", "people/maya@example.com"),
            (maya, None, None, "people/maya@example.com"),
            (PersonReader("maya@issue.test", "member"), "general", None, "people/maya@issue.test"),
            (ice, "r1", None, "chat/ทีมแอป"),
            (ice, None, "human:maya@example.com", "chat/มายา กับ ไอซ์"),
            (ice, None, None, "people/owner@example.com"),
            (writer, "general", None, "people/sifan@example.com"),
            (writer, None, None, "people/maya@example.com"),
        ):
            assert placement.folder(reader, room, other) == f"{expected}/{today}"
        db.add(EventRecord(id="other-request", network_id=ws, type="workspace.message.posted",
                           source="human:other@example.com", target="channel/general", timestamp=200,
                           payload={"content": "Another report"}, metadata_={"target_agents": ["writer"]}))
        db.flush()
        assert placement.folder(writer, "general", None) == f"people/maya@example.com/{today}"


def test_file_placement_free_path_only_counts_active_names_in_the_workspace(db):
    """FilePlacement.free_path takes the next numbered name from the local active folder."""
    workspace = Workspace(name="File names")
    foreign = Workspace(name="Other file names")
    db.add_all([workspace, foreign])
    db.flush()
    folder = f"chat/ทีมแอป/{day()}"
    for owner, path, status in (
        (workspace.id, "สเปก งานใหม่.pdf", "active"),
        (workspace.id, "สเปก งานใหม่ (2).pdf", "deleted"),
        (foreign.id, "สเปก งานใหม่ (2).pdf", "active"),
    ):
        db.add(FileRecord(workspace_id=owner, filename=f"{folder}/{path}", content_type="application/pdf", size=3,
                          uploaded_by="human:maya@example.com", storage_key=path, status=status))
    db.flush()
    with open_read_scope(db, workspace.id):
        assert PostgresFilePlacement().free_path(folder, "สเปก งานใหม่.pdf") == f"{folder}/สเปก งานใหม่ (2).pdf"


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


def test_a_file_sent_in_a_room_goes_to_its_folder_for_the_day(client, db, workspace, monkeypatch, tmp_path):
    _room(db, workspace, "r1", "ทีมแอป")
    first = _send(client, db, workspace, monkeypatch, tmp_path, "สเปก งานใหม่.pdf", channel_name="r1")
    again = _send(client, db, workspace, monkeypatch, tmp_path, "สเปก งานใหม่.pdf", channel_name="r1")
    assert first == f"chat/ทีมแอป/{day()}/สเปก งานใหม่.pdf"
    assert again == f"chat/ทีมแอป/{day()}/สเปก งานใหม่ (2).pdf"


def test_a_one_to_one_chats_file_goes_to_the_folder_both_sides_share(client, db, workspace, monkeypatch, tmp_path):
    _person(db, workspace, "maya@example.com", "มายา")
    _person(db, workspace, "bee@example.com", "บี")
    mine = _send(client, db, workspace, monkeypatch, tmp_path, "a.png", dm_with="bee@example.com")
    theirs = _send(client, db, workspace, monkeypatch, tmp_path, "b.png", email="bee@example.com",
                   dm_with="human:maya@example.com")
    assert mine == f"chat/บี กับ มายา/{day()}/a.png"
    assert theirs == f"chat/บี กับ มายา/{day()}/b.png"
