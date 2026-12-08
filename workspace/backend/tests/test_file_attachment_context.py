"""The attachment data an agent runtime receives, with the Files ports in memory."""

import base64
from contextlib import nullcontext

import pytest

from app.boundary import files as boundary
from app.business.files import AgentReader, FileReads
from app.services.message_attachments import attachments_note, run_files
from tests.fakes.files import File, MemoryAccess, MemoryContent, MemoryRecords


PHOTO = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
NOTES = b"the plan is in here"


@pytest.fixture
def setup_database():
    """No Workspace database is needed to exercise the Files context port."""


@pytest.fixture
def attachments(monkeypatch):
    log = []
    access = MemoryAccess(log, members={"openagents:agent-alpha": AgentReader("agent-alpha")})
    records = MemoryRecords(log, workspace="test", access=access)
    content = MemoryContent(log)
    reads = FileReads(records, content, access, lambda: 1048576)
    for key, name, mime, data in (
        ("text", "notes.txt", "text/plain", NOTES), ("photo", "lunch.jpg", "image/jpeg", PHOTO),
        ("image", "photo.png", "image/png", b"\x89PNG\r\n\x1a\n\x00\x00"),
    ):
        file = File(key, name, workspace_id="test", visibility="public", content_type=mime, size=len(data))
        records.records[key] = file
        content.stored[file.storage_key] = data
    monkeypatch.setattr(boundary, "_operations", reads, raising=False)
    monkeypatch.setattr(boundary, "_open_scope", lambda *_: nullcontext(), raising=False)


def event(event_id, *entries):
    return {"id": event_id, "source": "openagents:agent-alpha", "payload": {"attachments": list(entries)}}


def test_missing_file_is_omitted_from_the_agents_context(attachments):
    message = event("e2", {"fileId": "00000000-0000-0000-0000-000000000000"})
    assert attachments_note(None, "test", message) == ""


def test_binary_attachment_is_named_instead_of_being_read_as_text(attachments):
    note = attachments_note(None, "test", event("e3", {"fileId": "image"}))
    assert "photo.png" in note and "cannot open here" in note


def test_photo_bytes_go_in_the_run_once_and_the_text_stays_in_the_note(attachments):
    message = event("e4", {"fileId": "photo", "filename": "lunch.jpg"}, {"fileId": "text"})
    sent = run_files(None, "test", message, max_bytes=1024)
    assert list(sent) == ["photo"]
    assert sent["photo"] == {"name": "lunch.jpg", "mime": "image/jpeg", "data": base64.b64encode(PHOTO).decode()}
    note = attachments_note(None, "test", message, sent=set(sent))
    assert "lunch.jpg" not in note and "the plan is in here" in note


def test_photo_too_large_for_the_run_is_named_in_the_note(attachments):
    message = event("e5", {"fileId": "photo"})
    sent = run_files(None, "test", message, max_bytes=4)
    assert sent == {}
    assert "lunch.jpg" in attachments_note(None, "test", message, sent=set(sent))
