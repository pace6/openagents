"""Shared credentials at the ASGI boundary with a memory token source."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import shared_token_guard
from app.config import config

PERSON = "test@example.com"
SECRET = "test-secret-0123456789abcdef-0123456789"
SHARED = "test-workspace-token"
FRESH = "fresh-workspace-token"


@pytest.fixture
def setup_database():
    """The guard takes token facts from memory."""


def _set(monkeypatch, name, value):
    from app import firebase_auth
    from app.routers import door_auth

    for holder in {id(c): c for c in (config, firebase_auth.config, door_auth.config)}.values():
        monkeypatch.setattr(holder, name, value)


@pytest.fixture
def guard_boundary(monkeypatch):
    from app.firebase_auth import mint_workspace_session

    monkeypatch.setenv("SHARED_TOKEN_NEEDS_PERSON", "1")
    _set(monkeypatch, "WORKSPACE_SESSION_SECRET", SECRET)
    bearer, _ = mint_workspace_session({"email": PERSON, "display_name": None, "email_verified": True})
    tokens = [SHARED]
    upstream = FastAPI()

    @upstream.get("/v1/cloud-agents")
    @upstream.get("/v1/files/{file_id}")
    @upstream.post("/v1/token/resolve")
    @upstream.post("/v1/nodes/heartbeat")
    def allowed():
        return {}

    @upstream.post("/v1/workspaces")
    def create(body: dict):
        if body["name"] == "Fresh":
            tokens.append(FRESH)
            return {"data": {"workspaceId": "fresh", "token": FRESH}}
        return {"data": {"workspaceId": "another"}}

    return SimpleNamespace(client=TestClient(shared_token_guard.SharedTokenGuard(upstream, load_tokens=lambda: tokens)),
                           bearer=bearer)


def _list(client, headers):
    return client.get("/v1/cloud-agents", params={"network": "test"}, headers=headers)


def test_off_by_default_the_token_works_alone(guard_boundary, monkeypatch):
    monkeypatch.delenv("SHARED_TOKEN_NEEDS_PERSON", raising=False)
    assert _list(guard_boundary.client, {"X-Workspace-Token": SHARED}).status_code == 200


def test_the_token_alone_is_refused(guard_boundary):
    response = _list(guard_boundary.client, {"X-Workspace-Token": SHARED})
    assert response.status_code == 403
    assert "signed-in person" in response.json()["message"]


@pytest.mark.parametrize("location", ["query", "body"])
def test_the_token_outside_headers_is_refused(guard_boundary, location):
    if location == "query":
        response = guard_boundary.client.get(f"/v1/files/{uuid.uuid4()}", params={"token": SHARED})
    else:
        response = guard_boundary.client.post("/v1/token/resolve", json={"token": SHARED})
    assert response.status_code == 403


def test_a_signed_in_person_with_the_token_gets_in(guard_boundary):
    headers = {"X-Workspace-Token": SHARED, "Authorization": f"Bearer {guard_boundary.bearer}"}
    assert _list(guard_boundary.client, headers).status_code == 200


def test_a_made_up_bearer_does_not_count_as_a_person(guard_boundary):
    headers = {"X-Workspace-Token": SHARED, "Authorization": "Bearer not-a-session"}
    assert _list(guard_boundary.client, headers).status_code == 403


def test_the_guard_passes_a_device_credential(guard_boundary):
    token = "device-" + "x" * 40
    response = guard_boundary.client.post("/v1/nodes/heartbeat", headers={"X-Workspace-Token": token},
                                          json={"node_id": "device"})
    assert response.status_code == 200


def test_a_request_without_the_token_passes_untouched(guard_boundary):
    assert guard_boundary.client.post("/v1/workspaces", json={"name": "Another"}).status_code == 200


def test_a_brand_new_workspaces_token_is_refused_at_once(guard_boundary):
    made = guard_boundary.client.post("/v1/workspaces", json={"name": "Fresh"}).json()["data"]
    response = guard_boundary.client.get("/v1/cloud-agents", params={"network": made["workspaceId"]},
                                         headers={"X-Workspace-Token": made["token"]})
    assert response.status_code == 403


def test_a_link_in_the_referer_or_a_cookie_is_not_a_credential(guard_boundary):
    page = f"https://pace6.erawan.cloud/test?token={SHARED}"
    response = guard_boundary.client.post("/v1/workspaces", json={"name": "Another"},
                                          headers={"Referer": page, "Cookie": f"oa_workspace={SHARED}"})
    assert response.status_code == 200


def test_the_door_session_moved_out_of_v1(client, integration_app, monkeypatch):
    from app.database import get_db

    monkeypatch.delenv("SHARED_TOKEN_NEEDS_PERSON", raising=False)
    monkeypatch.setitem(integration_app.dependency_overrides, get_db, lambda: None)
    _set(monkeypatch, "DOOR_EMAIL_HEADER", "X-Forwarded-Email")
    _set(monkeypatch, "WORKSPACE_SESSION_SECRET", SECRET)
    assert client.post("/v1/auth/door-session", headers={"X-Forwarded-Email": PERSON}).status_code == 404
    response = client.post("/door/session", headers={"X-Forwarded-Email": PERSON})
    assert response.status_code == 200
    assert response.json()["data"]["email"] == PERSON
