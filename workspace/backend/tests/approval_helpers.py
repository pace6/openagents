"""Requests shared by the Approval and Sharing characterization tests."""

from tests.characterization_helpers import machine, saved


def ask(client, workspace, *, headers=None, **fields):
    return client.post("/v1/approvals", headers=headers if headers is not None else machine(workspace), json={
        "network": workspace["id"], "channel": workspace["channel"]["name"],
        "kind": "external_send", "action": "Send the report",
        "source": "openagents:agent-alpha", **fields,
    })


def decide(client, workspace, approval_id, headers, decision="approve"):
    return client.post(f"/v1/approvals/{approval_id}/{decision}", headers=headers,
                       json={"network": workspace["id"]})


def upload_file(client, workspace, owner, data=b"report", name="report.txt", content_type="text/plain", *,
                visibility):
    upload = saved(client.post("/v1/files", headers=owner, data={"network": workspace["id"]},
                               files={"file": (name, data, content_type)}))
    saved(client.patch(f"/v1/files/{upload['id']}", headers=owner,
                       json={"network": workspace["id"], "visibility": visibility}))
    return upload["id"]


def upload_public_file(client, workspace, owner, data=b"report", name="report.txt", content_type="text/plain"):
    return upload_file(client, workspace, owner, data, name, content_type, visibility="public")


def ask_public(client, workspace, file_id, *, headers=None, **fields):
    return client.post("/v1/public-shares/requests", headers=headers if headers is not None else machine(workspace),
                       json={"network": workspace["id"], "channel": workspace["channel"]["name"],
                             "source": "openagents:agent-alpha", "kind": "file", "id": file_id,
                             "reason": "Share the report", **fields})


def publish_file(client, workspace, file_id, owner):
    return client.post("/v1/public-shares", headers=owner,
                       json={"network": workspace["id"], "kind": "file", "id": file_id})
