"""Run the connector's public MCP entry against the real HTTP routes."""

import json
import os
import shutil
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from sqlalchemy.orm import Session

from app.models import ApprovalRequest, WorkspaceMember
from tests.approval_helpers import decide, upload_public_file
from tests.characterization_helpers import saved, sign_in  # noqa: F401


@pytest.fixture
def live_url(integration_app):
    # The test fixture supplies the database. This socket only carries the
    # connector requests, so an application lifespan would run unrelated jobs.
    requests = []

    async def observe(scope, receive, send):
        if scope["type"] == "http":
            requests.append((scope["method"], scope["path"]))
        await integration_app(scope, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(observe, lifespan="off", access_log=False, log_config=None))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "Test HTTP listener did not start"
                time.sleep(0.02)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}", requests
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "Test HTTP listener did not stop"


def test_connector_waits_for_a_regular_request_but_returns_a_public_link_request_at_once(
    client, db, workspace, sign_in, live_url,
):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for the connector's real MCP entry")
    reviewer = sign_in(workspace, "connector-reviewer")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "connector-reviewer@issue.test"
    db.commit()
    file_id = upload_public_file(client, workspace, reviewer)
    endpoint, requests = live_url
    options = {
        "endpoint": endpoint,
        "workspaceId": workspace["id"],
        "channelName": workspace["channel"]["name"],
        "agentName": "agent-alpha",
        "token": workspace["token"],
    }
    connector = Path(__file__).resolve().parents[3] / "packages" / "agent-connector"
    process = subprocess.Popen(
        [node, "-e", "require('./src/mcp-server').runMcpServer(JSON.parse(process.env.OA_APPROVAL_MCP_TEST))"],
        cwd=connector, env={**os.environ, "OA_APPROVAL_MCP_TEST": json.dumps(options)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    with ThreadPoolExecutor(max_workers=1) as reads:
        def tool(id_, name, **args):
            process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": id_, "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }) + "\n")
            process.stdin.flush()
            line = reads.submit(process.stdout.readline).result(timeout=10)
            assert line, "The connector exited before replying to MCP"
            reply = json.loads(line)
            assert reply["id"] == id_
            result = reply["result"]
            assert not result.get("isError"), result["content"]
            return result["content"][0]["text"]

        try:
            pending = tool(1, "workspace_request_approval", kind="external_send", action="Send the report", wait_seconds=1)
            assert pending.startswith("PENDING —")
            with Session(db.get_bind()) as reader:
                (approval,) = reader.query(ApprovalRequest).all()
                assert approval.status == "pending" and approval.requested_by == "agent-alpha"
                approval_id = approval.id
            assert approval_id in pending
            assert requests == [("POST", "/v1/approvals"), ("GET", f"/v1/approvals/{approval_id}")]
            assert saved(decide(client, workspace, approval_id, reviewer))["status"] == "approved"
            assert tool(2, "workspace_check_approval", approval_id=approval_id).startswith("APPROVED —")

            requests.clear()
            pending_link = tool(3, "workspace_request_public_link", kind="file", id=file_id)
            assert "status: pending" in pending_link and "No link exists yet" in pending_link
            assert requests == [("POST", "/v1/public-shares/requests")]
            with Session(db.get_bind()) as reader:
                request = reader.query(ApprovalRequest).filter_by(kind="public_share_request").one()
                assert request.id in pending_link and request.status == "pending"
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            finally:
                process.stdout.close()
                process.stderr.close()
