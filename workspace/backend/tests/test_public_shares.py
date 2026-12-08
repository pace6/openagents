# -*- coding: utf-8 -*-
"""Public "anyone with the link" snapshot links to thread artifacts: who may
create, refresh, revoke and approve them, and what the unauthenticated routes
serve."""

from app.models import PublicShare
from tests.test_visibility import _bearer, _tok, no_push, people  # noqa: F401


def _upload(client, ws, headers, name="mine.txt", data=b"hello", content_type="text/plain"):
    r = client.post("/v1/files", files={"file": (name, data, content_type)},
                    data={"network": ws["id"]}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


def _link(client, ws, fid, headers, kind="file"):
    return client.get(f"/v1/public-shares?network={ws['id']}&kind={kind}&id={fid}", headers=headers)


def _create(client, ws, fid, headers, kind="file", expires_at=None):
    body = {"network": ws["id"], "kind": kind, "id": fid}
    if expires_at:
        body["expires_at"] = expires_at
    return client.post("/v1/public-shares", json=body, headers=headers)


def _token(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]["link"]["token"]


def test_owner_creates_a_link_anyone_can_open(client, workspace, people):
    mia = _bearer("mia", workspace)
    fid = _upload(client, workspace, mia, "报告.md", "# hi".encode(), "text/markdown")

    assert _link(client, workspace, fid, mia).json()["data"] == {"link": None, "can_manage": True}
    created = _create(client, workspace, fid, mia).json()["data"]["link"]
    token = created["token"]
    assert created["url"].endswith(f"/share/artifact/{token}")
    assert created["expires_at"] is None, "no expiry unless one is chosen"

    info = client.get(f"/v1/public/shares/{token}")
    assert info.status_code == 200
    assert info.json()["data"]["title"].endswith("报告.md")
    assert "/" not in info.json()["data"]["title"], "no folder path leaks out"
    assert info.json()["data"]["shared_at"]

    content = client.get(f"/v1/public/shares/{token}/content")
    assert content.status_code == 200
    assert content.content == "# hi".encode()
    assert content.headers["content-disposition"].startswith("attachment")
    assert content.headers["x-content-type-options"] == "nosniff"
    # The token is in the page URL: nothing may forward it as a Referer.
    assert content.headers["referrer-policy"] == "no-referrer"
    assert info.headers["referrer-policy"] == "no-referrer"


def test_trashing_revokes_and_restoring_does_not_revive(client, workspace, people):
    mia = _bearer("mia", workspace)
    fid = _upload(client, workspace, mia)
    token = _token(_create(client, workspace, fid, mia))
    trashed = client.post("/v1/files/trash", json={"network": workspace["id"], "file_ids": [fid]}, headers=mia)
    assert trashed.status_code == 200, trashed.text
    assert client.get(f"/v1/public/shares/{token}").status_code == 404
    trash_id = trashed.json()["data"]["entries"][0]["trash_id"]
    restored = client.post("/v1/files/trash/restore", json={"network": workspace["id"], "trash_ids": [trash_id]}, headers=mia)
    assert restored.status_code == 200, restored.text
    assert client.get(f"/v1/public/shares/{token}").status_code == 404
    assert _link(client, workspace, fid, mia).json()["data"]["link"] is None


# ---------------------------------------------------------------------------
# An agent asks; a person approves
# ---------------------------------------------------------------------------

def _agent_request(client, ws, fid, **extra):
    return client.post("/v1/public-shares/requests", json={
        "network": ws["id"], "channel": ws["channel"]["name"], "kind": "file", "id": fid,
        "source": "openagents:agent-alpha", "reason": "The user asked to share the report", **extra,
    }, headers={**_tok(ws), "X-Agent-Name": "agent-alpha"})


def test_an_agent_request_publishes_only_once_a_person_approves(client, db, workspace, people):
    mia = _bearer("mia", workspace)
    fid = _upload(client, workspace, mia, "report.md", b"# done", "text/markdown")
    assert client.patch(f"/v1/files/{fid}", json={"network": workspace["id"], "visibility": "public"}, headers=mia).status_code == 200

    r = _agent_request(client, workspace, fid)
    assert r.status_code == 200, r.text
    approval = r.json()["data"]
    assert approval["status"] == "pending" and approval["kind"] == "public_share_request"
    assert _link(client, workspace, fid, mia).json()["data"]["link"] is None, "nothing is published yet"
    # Asking twice files one request.
    assert _agent_request(client, workspace, fid).json()["data"]["id"] == approval["id"]

    # The agent's own token can't approve it.
    assert client.post(f"/v1/approvals/{approval['id']}/approve", json={"network": workspace["id"]},
                       headers=_tok(workspace)).status_code == 403

    done = client.post(f"/v1/approvals/{approval['id']}/approve", json={"network": workspace["id"]}, headers=mia)
    assert done.status_code == 200, done.text
    link = db.query(PublicShare).filter(PublicShare.resource_id == fid, PublicShare.revoked_at.is_(None)).one()
    assert link.created_by == "human:mia@acme.test"
    assert link.approval_id == approval["id"]
    assert link.token in done.json()["data"]["note"], "the agent is told the link"
    assert client.get(f"/v1/public/shares/{link.token}/content").content == b"# done"


def test_agents_cannot_snapshot_a_thread(client, workspace, people):
    agent = {**_tok(workspace), "X-Agent-Name": "agent-alpha"}
    r = client.post("/v1/shares", json={"network": workspace["id"], "channel": workspace["channel"]["name"]}, headers=agent)
    assert r.status_code == 403
