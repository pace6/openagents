"""Common HTTP setup for characterization tests."""

import uuid

import pytest

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import User, WorkspaceMembership


def machine(ws):
    return {"X-Workspace-Token": ws["token"]}


def saved(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.fixture
def sign_in(db, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "issue-wire-test-secret-at-least-32-bytes")

    def sign_in(ws, name, role="member"):
        email = f"{name}@issue.test"
        user = User(email=email, display_name=name.title())
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=ws["id"], user_id=user.id, role=role))
        db.commit()
        token, _ = mint_workspace_session(
            {"email": email, "display_name": user.display_name, "email_verified": True}
        )
        return {"Authorization": f"Bearer {token}"}

    return sign_in


def share_key():
    return "pub-" + uuid.uuid4().hex


def publish_share(client, key=None, headers=None, **overrides):
    body = {
        "idempotency_key": key or share_key(),
        "title": "PR reviewer",
        "agent_name": "pr-reviewer",
        "agent_type": "claude",
        "agent_display_name": "Claude Code",
        "owner_name": "Alex",
        "excerpts": [
            {"author": "owner", "text": "Review PR #18 for accessibility and missing tests."},
            {"author": "agent", "text": "I found one keyboard issue in the settings form."},
        ],
        "intro": "Paste a public GitHub pull request and mention me; I'll review it.",
    }
    body.update(overrides)
    return client.post("/v1/share/publish", json=body, headers=headers or {})


def published_share(client, **overrides):
    return saved(publish_share(client, **overrides))


def share_token(data):
    return data["guestUrl"].rsplit("/", 1)[1]


def join_share_guest(client, token, name="Maya"):
    return saved(client.post(f"/v1/guest-links/public/{token}/guests", json={"name": name}))
