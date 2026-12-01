# -*- coding: utf-8 -*-
"""
Pixel Team #75: POST /v1/files/{id}/move lets a person rename one file or
move it to another folder, as the bots' workspace_move_file does.

People: mia and olga are members, vic a viewer (tests/test_file_rights.py).
"""

from tests.test_file_rights import team, _add, _filename, _read_only  # noqa: F401
from tests.test_visibility import _bearer, people, no_push  # noqa: F401


def _move(client, ws, user, fid, path):
    return client.post(f"/v1/files/{fid}/move", headers=_bearer(user, ws), json={"network": ws["id"], "path": path})


def test_rename_and_move(client, db, team):
    ws = team
    fid = _add(db, ws, "Inbox/quote.pdf", "mia", "public")
    _add(db, ws, "Contracts/old.pdf", "mia", "public")
    r = _move(client, ws, "mia", fid, "Inbox/quote-v2.pdf")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["filename"] == "Inbox/quote-v2.pdf"
    assert r.json()["data"]["previous_filename"] == "Inbox/quote.pdf"
    # Into another folder, named in any letter case; it keeps that folder's own
    r = _move(client, ws, "mia", fid, "contracts/quote-v2.pdf")
    assert r.status_code == 200, r.text
    assert _filename(db, fid) == "Contracts/quote-v2.pdf"
    # To the top
    assert _move(client, ws, "mia", fid, "quote-v2.pdf").status_code == 200
    assert _filename(db, fid) == "quote-v2.pdf"
    # Where it is already: nothing changes
    assert _move(client, ws, "mia", fid, "quote-v2.pdf").status_code == 200


def test_refusals(client, db, team):
    ws = team
    fid = _add(db, ws, "Inbox/a.pdf", "mia", "public")
    _add(db, ws, "Inbox/b.pdf", "mia", "public")
    private = _add(db, ws, "Inbox/olga.pdf", "olga", "private")
    shared = _add(db, ws, "Inbox/shared.pdf", "olga", "private")
    _read_only(db, ws, shared, "mia")
    assert _move(client, ws, "mia", fid, "Inbox/b.pdf").status_code == 409
    assert _move(client, ws, "mia", fid, "Nowhere/a.pdf").status_code == 404
    assert _move(client, ws, "mia", fid, "Inbox/").status_code == 400
    assert _move(client, ws, "mia", fid, "inbox").status_code == 409  # a folder's name
    assert _move(client, ws, "vic", fid, "Inbox/c.pdf").status_code == 403
    assert _move(client, ws, "mia", private, "Inbox/mine.pdf").status_code == 404
    assert _move(client, ws, "mia", shared, "Inbox/mine.pdf").status_code == 403
    assert _move(client, ws, "mia", "no-such-id", "x.pdf").status_code == 404
    assert _filename(db, fid) == "Inbox/a.pdf"
    assert _filename(db, shared) == "Inbox/shared.pdf"
