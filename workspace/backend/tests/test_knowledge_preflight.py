import pytest

from app.config import config
from app.models import KnowledgeEntry
from app.storage import LocalFileStore
from scripts import check_knowledge_nul


def test_preflight_lists_every_refusal_and_treats_a_missing_file_as_empty(db, workspace, tmp_path, capsys, monkeypatch):
    store = LocalFileStore(str(tmp_path))
    monkeypatch.setattr(config, "FILE_STORAGE_BACKEND", "local")
    monkeypatch.setattr(config, "FILE_STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(check_knowledge_nul, "create_engine", lambda _: db.get_bind())
    monkeypatch.setattr(check_knowledge_nul, "get_file_store", lambda: store)
    wid = workspace["id"]
    inputs = {"nul-entry": b"bad\x00body", "utf8-entry": b"bad\xffbody", "missing-entry": b"removed", "unreadable-entry": b"directory"}
    for eid, body in inputs.items():
        key = store.save(wid, eid, "body.md", body)
        db.add(KnowledgeEntry(id=eid, workspace_id=wid, slug=eid, title=eid, storage_key=key, created_by="human:user"))
    db.commit()
    (tmp_path / wid / "missing-entry" / "body.md").unlink()
    unreadable = tmp_path / wid / "unreadable-entry" / "body.md"
    unreadable.unlink()
    unreadable.mkdir()

    assert check_knowledge_nul.main() != 0
    output = capsys.readouterr().out
    assert "NUL (U+0000): nul-entry" in output
    assert "invalid UTF-8: utf8-entry" in output
    assert "Unreadable legacy knowledge bodies: unreadable-entry" in output
    assert "will migrate as empty): missing-entry" in output

    unreadable.rmdir()
    for eid in ("nul-entry", "utf8-entry", "unreadable-entry"):
        store.save(wid, eid, "body.md", b"valid UTF-8")
    assert check_knowledge_nul.main() == 0
    assert "will migrate as empty): missing-entry" in capsys.readouterr().out


@pytest.mark.parametrize("present", [False, True], ids=["absent-path", "none-of-the-keys-found"])
def test_preflight_refuses_an_absent_or_wrong_file_store(db, workspace, tmp_path, capsys, monkeypatch, present):
    path = tmp_path / "legacy-files"
    if present:
        path.mkdir()
    monkeypatch.setattr(config, "FILE_STORAGE_BACKEND", "local")
    monkeypatch.setattr(config, "FILE_STORAGE_PATH", str(path))
    monkeypatch.setattr(check_knowledge_nul, "create_engine", lambda _: db.get_bind())
    monkeypatch.setattr(check_knowledge_nul, "get_file_store", lambda: LocalFileStore(str(path)))
    db.add(KnowledgeEntry(id="legacy-entry", workspace_id=workspace["id"], slug="first", title="First",
                          storage_key="legacy/path.md", created_by="human:user"))
    db.commit()

    assert check_knowledge_nul.main() != 0
    output = capsys.readouterr().out
    assert ("none of the keyed" if present else "configured local") in output
    assert "will migrate as empty" not in output
    assert path.exists() == present
