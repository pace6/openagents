"""Characterizations of the bot file tools and the message-attachment reads (#139 track B, push 1).

The bot tools run through the Grok MCP door here; the Dots and Claude MCP doors,
and the message-attachment reads through the callers that run in production,
are in test_files_characterization_doors.py. The attachment pins below call the
shared reads directly, for the rules each caller inherits.
"""

import pytest

import time

from sqlalchemy import select

from app.firebase_auth import mint_workspace_session
from app.models import EventRecord, FileRecord
from app.services.message_attachments import attachments_note, has_files, readable_attachments, run_files
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import add_file, event_types, outside_world, row, store  # noqa: F401
from tests.test_bot_files import _said, _setup_files
from tests.test_grokbot import OWNER, _call, _grant, session_secret  # noqa: F401

pytestmark = pytest.mark.smoke


def _person(email):
    token, _ = mint_workspace_session({"email": email, "display_name": email, "email_verified": True})
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Bot tools
# ---------------------------------------------------------------------------

def test_a_bot_restores_an_entry_only_when_it_reads_every_record_of_it(client, workspace, db, monkeypatch, store):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    ws = workspace["id"]
    # Reports holds q3 (public), salary (the owner's private) and board (SOMEONE's private).
    trashed = saved(client.post("/v1/files/trash", headers=machine(workspace), json={"network": ws, "paths": ["Reports"]}))
    entry = trashed["entries"][0]["trash_id"]
    listed = _said(_call(client, key, "workspace_list_files", {"reference": ref, "trash": True}))
    # The bot's list shows the entry, counting the two records it may read.
    assert "folder Reports, 2 files" in listed and entry in listed
    refused = _call(client, key, "workspace_manage_files", {"reference": ref, "action": "restore", "trash_id": entry})
    assert refused["isError"] is True and "No trash entry with that trash_id that you may see." in _said(refused)
    assert {row(db, fid).status for fid in (ids["q3"], ids["salary"], ids["board"])} == {"deleted"}
    # The owner, on the web, finds the entry by one readable record and is refused on the unseen one.
    web = client.post("/v1/files/trash/restore", headers=_person(OWNER) | machine(workspace),
                      json={"network": ws, "trash_ids": [entry]})
    assert (web.status_code, web.json()["message"]) == (403, "You cannot change 1 of the files in this trash entry")
    assert saved(client.post("/v1/files/trash/restore", headers=machine(workspace),
                             json={"network": ws, "trash_ids": [entry]}))["restored_count"] == 3
    assert event_types(db, workspace) == ["workspace.folder.deleted", "workspace.file.restored"]


def test_a_bot_reads_a_file_attached_to_its_wake_with_the_senders_rights(client, workspace, db, monkeypatch, store):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    # Once others may call it, the bot no longer reaches its owner's private files itself.
    _grant(db, workspace, "agent", "grok", "human", "teammate@pace6.tech")
    wake = db.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                EventRecord.type == "workspace.message.posted")).one()
    wake.payload = {**wake.payload, "attachments": [{"fileId": ids["salary"], "filename": "pay.md"}]}
    db.commit()
    attached = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": ids["salary"]})
    assert attached["isError"] is False and "Band C pays 80k." in _said(attached)
    # A text answer names the file as the message sent it, not by its path in Files.
    assert _said(attached).startswith(f"--- pay.md (text/markdown, file_id {ids['salary']}) ---")
    by_path = _call(client, key, "workspace_read_file", {"reference": ref, "path": "Reports/salary.md"})
    assert by_path["isError"] is True and "Band C" not in str(by_path)


def test_a_refused_bot_write_saves_nothing_and_records_nothing(client, workspace, db, monkeypatch, store):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    before = db.scalars(select(FileRecord.id)).all()
    refused = _call(client, key, "workspace_manage_files", {"reference": ref, "action": "trash", "path": "Reports"})
    assert refused["isError"] is True and _said(refused) == "Refused: You cannot change 1 of the files in this folder"
    assert sorted(db.scalars(select(FileRecord.id)).all()) == sorted(before)
    assert {row(db, fid).status for fid in ids.values()} == {"active"}
    assert event_types(db, workspace) == []


def test_a_bot_write_commits_then_records_as_the_bot(client, workspace, db, monkeypatch, store):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    made = _call(client, key, "workspace_manage_files", {"reference": ref, "action": "create_folder", "path": "Plans"})
    assert made["isError"] is False
    moved = _call(client, key, "workspace_manage_files",
                  {"reference": ref, "action": "move", "file_id": ids["q3"], "to": "Plans/"})
    assert moved["isError"] is False
    trashed = _call(client, key, "workspace_manage_files", {"reference": ref, "action": "trash", "path": "Plans"})
    assert trashed["isError"] is False
    rows = db.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                EventRecord.type.like("workspace.f%")).order_by(EventRecord.timestamp)).all()
    assert [(r.type, r.source) for r in rows] == [
        ("workspace.folder.created", "openagents:grok"),
        ("workspace.file.updated", "openagents:grok"),
        ("workspace.folder.deleted", "openagents:grok"),
    ]
    keep = db.scalars(select(FileRecord).where(FileRecord.filename == "Plans/.keep")).one()
    assert (keep.owner, keep.uploaded_by, keep.visibility) == ("openagents:grok", "openagents:grok", "public")


# ---------------------------------------------------------------------------
# Message attachments
# ---------------------------------------------------------------------------

def _message(source, files, *, target="channel/general", timestamp=None, content="see"):
    return {"id": f"m-{time.time_ns()}", "source": source, "target": target,
            "timestamp": timestamp or int(time.time() * 1000),
            "payload": {"content": content, "attachments": [{"fileId": f, "filename": f"name-{i}.md"}
                                                            for i, f in enumerate(files)]}}


def test_at_most_five_attached_files_are_read_in_message_order(db, workspace, store):
    files = [add_file(db, workspace, store, f"n{i}.md", "human:someone@issue.test", "public",
                      data=f"text {i}".encode()) for i in range(6)]
    message = _message("openagents:agent-alpha", list(reversed(files)))
    found = readable_attachments(db, workspace["id"], message)
    assert [(record.id, name) for record, name in found] == [(f, f"name-{i}.md") for i, f in enumerate(reversed(files))][:5]
    note = attachments_note(db, workspace["id"], message)
    assert [line for line in note.splitlines() if line.startswith("---")] == [
        f"--- name-{i}.md (text/markdown) ---" for i in range(5)]


def test_the_sender_and_a_named_reader_must_both_read_a_file(db, workspace, store, sign_in):
    sign_in(workspace, "mia")
    private = add_file(db, workspace, store, "mine.md", "human:mia@issue.test", "private", data=b"mine")
    message = _message("human:mia@issue.test", [private])
    assert [r.id for r, _ in readable_attachments(db, workspace["id"], message)] == [private]
    assert readable_attachments(db, workspace["id"], message, reader_address="openagents:agent-alpha") == []
    assert not has_files(db, workspace["id"], message, reader_address="openagents:agent-alpha")
    # A sender the server cannot resolve reads nothing, whatever the file.
    public = add_file(db, workspace, store, "open.md", "human:mia@issue.test", "public")
    assert readable_attachments(db, workspace["id"], _message("human:user", [public])) == []
    assert readable_attachments(db, workspace["id"], _message("openagents:nobody", [public])) == []


def test_a_message_without_files_takes_the_senders_files_from_the_fifteen_minutes_before(db, workspace, store):
    photo = add_file(db, workspace, store, "lunch.jpg", "human:someone@issue.test", "public",
                     data=b"\x89PNGxx", content_type="image/jpeg")
    now = int(time.time() * 1000)
    for gap, event_id in ((15 * 60 * 1000, "at-the-edge"), (15 * 60 * 1000 + 1, "just-before")):
        db.add(EventRecord(id=event_id, network_id=workspace["id"], type="workspace.message.posted",
                           source="openagents:agent-alpha", target="channel/general", timestamp=now - gap,
                           payload={"content": event_id, "attachments": [{"fileId": photo}]}, metadata_={}))
    db.commit()
    ask = _message("openagents:agent-alpha", [], timestamp=now, content="what is in it?")
    ask["payload"].pop("attachments")
    assert list(run_files(db, workspace["id"], ask, max_bytes=1024)) == [photo]
    # Another sender's earlier files are not taken, and a named reader takes only the message's own.
    other = {**ask, "source": "openagents:someone-else"}
    assert not has_files(db, workspace["id"], other)
    assert readable_attachments(db, workspace["id"], ask, reader_address="openagents:agent-alpha") == []
    edge = db.get(EventRecord, "just-before")
    db.delete(edge)
    db.get(EventRecord, "at-the-edge").timestamp = now - 15 * 60 * 1000 - 1
    db.commit()
    assert not has_files(db, workspace["id"], ask)
