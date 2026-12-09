"""Files credentials across successive receipts."""

from contextlib import contextmanager
from types import SimpleNamespace

from app.boundary import files as file_boundary, owned_change_recording
from app.models import Workspace
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.test_file_boundaries import file_http  # noqa: F401
from tests.test_grokbot import quiet_side_effects, session_secret  # noqa: F401

def test_file_batch_trash_and_restore_reread_the_shared_credential_for_every_receipt(file_http, monkeypatch):
    world = file_http
    mia = world.signed
    ws = world.workspace

    @contextmanager
    def rotate_after_record(db, workspace_id):
        workspace = db.get(Workspace, workspace_id)
        yield
        workspace.password_hash = f"receipt-rotation-{len(world.events)}"

    monkeypatch.setattr(file_boundary, "record_file_change", owned_change_recording.record_file_change)
    monkeypatch.setattr(owned_change_recording, "_files", SimpleNamespace(record_file_change=world.events.append))
    monkeypatch.setattr(owned_change_recording, "_open_scope", rotate_after_record)
    batch = world.client.post("/v1/files/upload", headers=mia, data={"network": ws, "path": ""},
                              files=[("files", ("a.md", b"a", "text/markdown")), ("files", ("b.md", b"b", "text/markdown"))])
    assert batch.status_code == 200, batch.text
    uploaded = [event for event in world.events if event.type == "workspace.file.uploaded"]
    assert sorted(e.payload["filename"] for e in uploaded) == ["a.md", "b.md"]
    ids = [e.payload["file_id"] for e in uploaded]
    world.access.acts["mia@issue.test"] = set(ids)
    trashed = saved(world.client.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": ids}))
    assert len(trashed["entries"]) == 2
    restored = saved(world.client.post("/v1/files/trash/restore", headers=mia, json={
        "network": ws, "trash_ids": [e["trash_id"] for e in trashed["entries"]]}))
    assert len(restored["entries"]) == 2
    assert [event.type for event in world.events] == [
        "workspace.file.uploaded", "workspace.file.uploaded",
        "workspace.file.deleted", "workspace.file.deleted",
        "workspace.file.restored", "workspace.file.restored",
    ]
