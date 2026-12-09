"""Signed room setup shared by the event and image Boundary tests."""

import pytest

from app.config import config
from app.models import Channel, ChannelHumanMember, ChannelMember, WorkspaceMember
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401


@pytest.fixture
def ann(workspace, sign_in):
    return sign_in(workspace, "ann")


@pytest.fixture
def thread(db, workspace, ann, sign_in, monkeypatch):
    sign_in(workspace, "ben")
    monkeypatch.setattr(config, "ROUTER_LLM_ENABLED", False)
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "ann@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="ann@issue.test", status="online"))
    room = Channel(workspace_id=workspace["id"], name="routing-test", title="Routing test",
                   status="active", visibility="private")
    db.add(room)
    db.flush()
    db.add_all(ChannelMember(channel_id=room.id, agent_name=name) for name in ("agent-alpha", "agent-beta"))
    db.add_all(ChannelHumanMember(channel_id=room.id, user_email=email)
               for email in ("ann@issue.test", "ben@issue.test"))
    db.commit()
    return room
