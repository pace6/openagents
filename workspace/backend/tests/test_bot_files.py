"""Bots and the team's Files (Pixel Team #70): list, read, upload, organise, trash and restore."""

import base64
import uuid
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from app.config import config
from app.models import FileRecord, WorkspaceMember
from app.storage import get_file_store
from tests.test_grokbot import (  # noqa: F401  (the autouse fixtures apply here too)
    OWNER, _add_grok, _call, _grant, _mcp, _route, _setup, _team_role, _wake_for, quiet_side_effects, session_secret,
)

SOMEONE = "human:someone@pace6.tech"


def _file(db, ws, filename, text="x", owner=SOMEONE, visibility="public", content_type="text/markdown"):
    fid = str(uuid.uuid4())
    data = text.encode()
    key = get_file_store().save(ws["id"], fid, filename.rsplit("/", 1)[-1], data)
    db.add(FileRecord(id=fid, workspace_id=ws["id"], filename=filename, content_type=content_type, size=len(data),
                      storage_key=key, uploaded_by=owner, owner=owner, visibility=visibility))
    db.commit()
    return fid


def _setup_files(client, ws, db, monkeypatch, role="member"):
    _add_grok(client, ws)
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "grok")).scalar_one()
    member.owner_email = OWNER
    db.commit()
    if role:
        _team_role(db, ws, OWNER, role)
    ids = {
        "q3": _file(db, ws, "Reports/q3.md", "Revenue up 12%."),
        "salary": _file(db, ws, "Reports/salary.md", "Band C pays 80k.", f"human:{OWNER}", "private"),
        "board": _file(db, ws, "Reports/board.md", "Raise in March.", SOMEONE, "private"),
        "keep": _file(db, ws, "Empty/.keep", "", SOMEONE, "public", "text/plain"),
    }
    wake = _wake_for(db, ws, _route(db, "grok"), monkeypatch)
    return ids, wake["reference"], _setup(client, ws)["connectionKey"]


def _said(result) -> str:
    return result["content"][0]["text"]


def _record(db, fid):
    db.expire_all()
    return db.get(FileRecord, fid)


def _by_name(db, ws, filename):
    db.expire_all()
    return db.execute(select(FileRecord).where(FileRecord.workspace_id == ws["id"], FileRecord.filename == filename,
                                               FileRecord.status == "active")).scalar_one_or_none()


def test_a_bot_lists_and_reads_what_its_owner_may(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    top = _said(_call(client, key, "workspace_list_files", {"reference": ref}))
    assert "Reports/ (2 files)" in top and "Empty/ (0 files)" in top
    listed = _said(_call(client, key, "workspace_list_files", {"reference": ref, "folder": "reports"}))
    assert f"Reports/q3.md · text/markdown" in listed and ids["salary"] in listed
    assert "board" not in listed
    by_path = _call(client, key, "workspace_read_file", {"reference": ref, "path": "Reports/q3.md"})
    assert by_path["isError"] is False and "Revenue up 12%." in _said(by_path)
    by_id = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": ids["salary"]})
    assert by_id["isError"] is False and "Band C pays 80k." in _said(by_id)
    hidden = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": ids["board"]})
    assert hidden["isError"] is True and "Raise in March" not in str(hidden)
    # Without a wake, by its name: Files need no message.
    free = _call(client, key, "workspace_read_file", {"bot": "grok", "path": "Reports/q3.md"})
    assert free["isError"] is False and "Revenue up 12%." in _said(free)


def test_a_bot_others_may_call_does_not_reach_its_owners_private_files(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _grant(db, workspace, "agent", "grok", "human", "teammate@pace6.tech")
    listed = _said(_call(client, key, "workspace_list_files", {"reference": ref, "folder": "Reports"}))
    assert "q3.md" in listed and "salary" not in listed
    assert _call(client, key, "workspace_read_file", {"reference": ref, "file_id": ids["salary"]})["isError"] is True
    moved = _call(client, key, "workspace_manage_files",
                  {"reference": ref, "action": "trash", "file_id": ids["salary"]})
    assert moved["isError"] is True and _record(db, ids["salary"]).status == "active"


def test_a_bot_uploads_text_base64_and_a_url_into_a_folder_it_makes(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    unasked = _call(client, key, "workspace_upload_file",
                    {"reference": ref, "folder": "Notes", "name": "a.md", "text": "# A"})
    assert unasked["isError"] is True and "create_folder true" in _said(unasked)
    assert _by_name(db, workspace, "Notes/a.md") is None

    made = _call(client, key, "workspace_upload_file",
                 {"reference": ref, "folder": "Notes", "create_folder": True, "name": "a.md", "text": "# A"})
    assert made["isError"] is False, made
    record = _by_name(db, workspace, "Notes/a.md")
    assert (record.owner, record.uploaded_by, record.channel_name, record.visibility) == (
        "openagents:grok", "openagents:grok", "general", None)
    assert get_file_store().read(record.storage_key) == b"# A"
    page = client.get("/v1/events", params={"network": workspace["id"], "type": "workspace.file.uploaded"},
                      headers={"X-Workspace-Token": workspace["token"]})
    assert page.status_code == 200, page.text
    (event,) = page.json()["data"]["events"]
    assert (event["source"], event["target"], event["visibility"]) == (
        "openagents:grok", "channel/general", "channel",
    )
    assert event["payload"]["file_id"] == record.id
    # A taken name is never overwritten; an existing folder is found whatever its case.
    again = _call(client, key, "workspace_upload_file", {"reference": ref, "folder": "notes", "name": "a.md",
                                                          "base64": base64.b64encode(b"\x89PNGdata").decode(),
                                                          "visibility": "public"})
    assert again["isError"] is False and "Notes/a (2).md" in _said(again)
    second = _by_name(db, workspace, "Notes/a (2).md")
    assert second.visibility == "public" and get_file_store().read(second.storage_key) == b"\x89PNGdata"
    assert get_file_store().read(_by_name(db, workspace, "Notes/a.md").storage_key) == b"# A"

    from app.net_security import SafeFetchResult
    fetched = SafeFetchResult(content=b"%PDF-1.7", status_code=200, headers={"content-type": "application/pdf"},
                              final_url="https://example.com/r/plan.pdf", truncated=False)
    with patch("app.infrastructure.file_download.safe_fetch", new=AsyncMock(return_value=fetched)):
        got = _call(client, key, "workspace_upload_file", {"reference": ref, "folder": "Notes",
                                                            "url": "https://example.com/r/plan.pdf"})
    assert got["isError"] is False, got
    pdf = _by_name(db, workspace, "Notes/plan.pdf")
    assert pdf.content_type == "application/pdf" and get_file_store().read(pdf.storage_key) == b"%PDF-1.7"
    page = SafeFetchResult(content=b"<html>", status_code=200, headers={"content-type": "text/html"},
                           final_url="https://example.com/", truncated=False)
    with patch("app.infrastructure.file_download.safe_fetch", new=AsyncMock(return_value=page)):
        refused = _call(client, key, "workspace_upload_file", {"reference": ref, "url": "https://example.com/"})
    assert refused["isError"] is True and "web page" in _said(refused)


def test_an_upload_meets_the_webs_limits(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    monkeypatch.setattr(config, "MAX_FILE_SIZE", 1024 * 1024)
    big = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "big.txt", "text": "x" * (1024 * 1024 + 1)})
    assert big["isError"] is True and "File too large. Maximum size: 1MB" in _said(big)
    bad = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "b.bin", "base64": "not base64!"})
    assert bad["isError"] is True and "Invalid base64" in _said(bad)
    keep = _call(client, key, "workspace_upload_file", {"reference": ref, "name": ".keep", "text": ""})
    assert keep["isError"] is True
    two = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "t.md", "text": "a", "base64": "YQ=="})
    assert two["isError"] is True and "exactly one" in _said(two)
    escape = _call(client, key, "workspace_upload_file", {"reference": ref, "folder": "../etc", "name": "t.md", "text": "a"})
    assert escape["isError"] is True
    db.expire_all()
    assert db.execute(select(FileRecord).where(FileRecord.uploaded_by == "openagents:grok")).first() is None


def test_a_bot_makes_moves_and_renames_files_and_folders(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    manage = lambda **a: _call(client, key, "workspace_manage_files", {"reference": ref, **a})  # noqa: E731

    assert manage(action="create_folder", path="Plans")["isError"] is False
    assert _by_name(db, workspace, "Plans/.keep").visibility == "public"
    assert manage(action="create_folder", path="plans")["isError"] is True   # there already, by another case

    assert manage(action="move", file_id=ids["q3"], to="Plans/")["isError"] is False
    assert _record(db, ids["q3"]).filename == "Plans/q3.md"
    assert manage(action="move", path="Plans/q3.md", to="Plans/q3-final.md")["isError"] is False
    assert _record(db, ids["q3"]).filename == "Plans/q3-final.md"
    taken = manage(action="move", file_id=ids["salary"], to="Plans/q3-final.md")
    assert taken["isError"] is True and _record(db, ids["salary"]).filename == "Reports/salary.md"
    nowhere = manage(action="move", file_id=ids["salary"], to="Nowhere/salary.md")
    assert nowhere["isError"] is True and "create_folder true" in _said(nowhere)

    folder = manage(action="move", path="Plans", to="Archive/Plans", create_folder=True)
    assert folder["isError"] is False, folder
    assert _record(db, ids["q3"]).filename == "Archive/Plans/q3-final.md"
    assert _by_name(db, workspace, "Archive/Plans/.keep") is not None


def test_a_bot_trashes_and_restores_and_never_purges(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    manage = lambda **a: _call(client, key, "workspace_manage_files", {"reference": ref, **a})  # noqa: E731
    names = {t["name"] for t in _mcp(client, key, "tools/list").json()["result"]["tools"]}
    assert not any("purge" in n for n in names)
    assert manage(action="purge", path="Reports")["isError"] is True

    gone = manage(action="trash", path="Reports/q3.md")
    assert gone["isError"] is False, gone
    q3 = _record(db, ids["q3"])
    assert q3.status == "deleted" and q3.trash_id
    trash = _said(_call(client, key, "workspace_list_files", {"reference": ref, "trash": True}))
    assert f"file Reports/q3.md" in trash and q3.trash_id in trash
    # A file that took its name in the meantime keeps it; the restored one lands beside it.
    _file(db, workspace, "Reports/q3.md", "New.")
    back = manage(action="restore", trash_id=q3.trash_id)
    assert back["isError"] is False, back
    assert _record(db, ids["q3"]).status == "active" and _record(db, ids["q3"]).filename == "Reports/q3 (2).md"

    # The folder holds somebody else's private file: the bot may not trash all of it, so nothing moves.
    blocked = manage(action="trash", path="Reports")
    assert blocked["isError"] is True and "You cannot change 1 of the files" in _said(blocked)
    assert _record(db, ids["salary"]).status == "active" and _record(db, ids["board"]).status == "active"
    empty = manage(action="trash", path="Empty")
    assert empty["isError"] is False
    keep = _record(db, ids["keep"])
    assert keep.status == "deleted" and get_file_store().read(keep.storage_key) == b""
    assert manage(action="restore", trash_id=keep.trash_id)["isError"] is False
    assert _record(db, ids["keep"]).status == "active"


def test_a_bot_acts_only_on_what_it_may_and_only_while_its_owner_is_in_the_team(client, workspace, db, monkeypatch):
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch, role=None)
    manage = lambda **a: _call(client, key, "workspace_manage_files", {"reference": ref, **a})  # noqa: E731
    # Its owner has left the team: it still reads, it changes nothing.
    assert _call(client, key, "workspace_list_files", {"reference": ref})["isError"] is False
    left = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "a.md", "text": "a"})
    assert left["isError"] is True and "no longer in this team" in _said(left)
    assert manage(action="trash", file_id=ids["q3"])["isError"] is True
    # A viewer may upload and use the trash on the web, so the viewer's bot may too.
    _team_role(db, workspace, OWNER, "viewer")
    assert _call(client, key, "workspace_upload_file", {"reference": ref, "name": "a.md", "text": "a"})["isError"] is False
    assert manage(action="trash", file_id=ids["q3"])["isError"] is False
    # Never somebody else's private file, which it cannot even see.
    for action, extra in (("trash", {}), ("move", {"to": "Reports/b.md"})):
        got = manage(action=action, file_id=ids["board"], **extra)
        assert got["isError"] is True and "Raise in March" not in str(got)
    board = _record(db, ids["board"])
    assert (board.status, board.filename) == ("active", "Reports/board.md")
    # Shared with it to read only: it reads, it does not move.
    _grant(db, workspace, "file", ids["board"], "agent", "grok", ("read",))
    assert _call(client, key, "workspace_read_file", {"reference": ref, "file_id": ids["board"]})["isError"] is False
    refused = manage(action="move", file_id=ids["board"], to="Reports/b.md")
    assert refused["isError"] is True and _record(db, ids["board"]).filename == "Reports/board.md"


def test_pixel_bot_reaches_files_through_bot_tools(client, workspace, db, monkeypatch):
    from app.models import CloudAgentConfig
    from app.services import bot_issues
    ids, _, _ = _setup_files(client, workspace, db, monkeypatch)
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "grok")).scalar_one()
    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{OWNER}")
    assert "workspace_manage_files" in bot_issues.run_note(reference, tool_only=True)
    # A file on the bot's own computer is not in the room until it is uploaded (2026-12-03: pixa said
    # it had sent a video it never uploaded).
    assert "never say you sent or attached a file" in bot_issues.run_note(reference, tool_only=True)

    def tool(name, args):
        r = client.post("/v1/bot-tools", json={"reference": reference, "tool": name, "args": args})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    assert "Reports/q3.md" in tool("workspace_list_files", {"folder": "Reports"})["text"]
    saved = tool("workspace_upload_file", {"folder": "Notes", "create_folder": True, "name": "n.md", "text": "hi"})
    assert saved["ok"] is True, saved
    assert _by_name(db, workspace, "Notes/n.md").owner == "openagents:grok"
    assert "hi" in tool("workspace_read_file", {"path": "Notes/n.md"})["text"]
    photo = _file(db, workspace, "Notes/p.png", "png", content_type="image/png")
    shown = tool("workspace_read_file", {"file_id": photo})
    assert shown["ok"] is False and "text only" in shown["text"]
    assert tool("workspace_manage_files", {"action": "trash", "path": "Notes"})["ok"] is True
    assert _by_name(db, workspace, "Notes/n.md") is None


def test_a_bot_that_names_no_folder_saves_where_it_was_asked_that_day(client, workspace, db, monkeypatch):
    # pixel-team #149, #151: never the top level of Files.
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    saved = _call(client, key, "workspace_upload_file", {"reference": ref, "name": "build.log", "text": "ok"})
    assert saved["isError"] is False, saved
    from app.services.chat_files import day
    # Asked in no room: the asker's own folder, else its owner's, for the day.
    record = _by_name(db, workspace, f"people/{OWNER}/{day()}/build.log")
    assert record is not None and get_file_store().read(record.storage_key) == b"ok"
