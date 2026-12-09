"""Erawan Builder's door (routers/erawan_builder.py) with the Workspace API client and the post faked,
and forward_builder_progress (app/business/workspace_clients.py) with BuilderProgress faked."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.business.workspace_clients import BuilderProgressForwarding, BuilderProgressLine
from app.config import config
from app.routers import erawan_builder
from tests.unit.shared_facts import MemoryRooms, room_value

OWNER = "owner@team.test"
BUILDER = "erawan-builder"


class FakeApi:
    """Yumi's WorkspaceApi as the door uses it: a room-create event answered with the room's name."""
    made: list = []

    def __init__(self, workspace_id, acting_email):
        self.workspace_id, self.acting_email = workspace_id, acting_email

    async def post(self, path, json=None):
        FakeApi.made.append((self.workspace_id, self.acting_email, path, json))
        return {"ok": True, "data": {"metadata": {"channel_name": "job-room"}}}


@pytest.fixture
def door(monkeypatch):
    from app.services import cloud_agent, yumi

    posted = []

    async def post_response(db, workspace_id, channel, agent, text, depth, explicit_targets=None, **kw):
        posted.append((workspace_id, channel, agent, text, explicit_targets))

    @contextmanager
    def scope(db, workspace_id):
        assert workspace_id == "ws-1"
        yield

    FakeApi.made = []
    monkeypatch.setattr(yumi, "WorkspaceApi", FakeApi)
    monkeypatch.setattr(cloud_agent, "_post_response", post_response)
    monkeypatch.setattr(erawan_builder, "_workspace", lambda db: SimpleNamespace(id="ws-1"))
    monkeypatch.setattr(config, "ERAWAN_BUILDER_OWNER", OWNER)
    monkeypatch.setattr(config, "ERAWAN_BUILDER_AGENT", BUILDER)
    monkeypatch.setattr(erawan_builder, "_rooms", MemoryRooms([room_value("job-room")]))
    monkeypatch.setattr(erawan_builder, "_open_scope", scope)
    return posted


@pytest.mark.parametrize("wake, posted_wake", [([], []), (["builder-claude"], ["builder-claude"])])
def test_a_job_opens_the_owners_room_and_the_builder_posts_the_brief(door, wake, posted_wake):
    body = erawan_builder.NewJob(job=12, title="งานเว็บ #12 · ไฟดี", text="ธุรกิจ: ติดตั้งที่ชาร์จ EV", wake=wake)
    assert asyncio.run(erawan_builder.open_job(body, db=None)) == {"channel": "channel/job-room"}
    (workspace, acting, path, event), = FakeApi.made
    assert (workspace, acting, path) == ("ws-1", OWNER, "/v1/events")
    assert event["type"] == "network.channel.create" and event["source"] == f"human:{OWNER}"
    assert event["payload"] == {"title": "งานเว็บ #12 · ไฟดี", "participants": [BUILDER, *wake]}
    # Posted by the builder agent, waking exactly the named workers: nobody when none is named.
    assert door == [("ws-1", "channel/job-room", BUILDER, "ธุรกิจ: ติดตั้งที่ชาร์จ EV", posted_wake)]


@pytest.mark.parametrize("wake", [[], ["builder-claude"]])
def test_a_line_goes_into_the_jobs_room_and_an_unknown_room_is_404(door, wake):
    line = erawan_builder.JobLine(channel="channel/job-room", text="ลูกค้า: มีรูป 6 รูป", wake=wake)
    assert asyncio.run(erawan_builder.job_line(line, db=None)) == {}
    assert door == [("ws-1", "channel/job-room", BUILDER, "ลูกค้า: มีรูป 6 รูป", wake)]
    with pytest.raises(HTTPException) as missing:
        asyncio.run(erawan_builder.job_line(erawan_builder.JobLine(channel="channel/nope", text="x"), db=None))
    assert missing.value.status_code == 404 and len(door) == 1


class SentProgress:
    def __init__(self):
        self.sent = []

    def send(self, url, key, progress):
        self.sent.append((url, key, progress))


def _message(**fields):
    base = {"type": "workspace.message.posted", "source": "openagents:builder-claude", "target": "channel/job-1",
            "payload": {"message_type": "status", "content": "ความคืบหน้า: วางแบบเสร็จ"}}
    base.update(fields)
    return base


@pytest.mark.parametrize("workspace, message", [
    ("ws-2", _message()),
    ("ws-1", _message(payload={"message_type": "status", "content": "Thinking…"})),
    ("ws-1", _message(payload={"message_type": "chat", "content": "ความคืบหน้า: x"})),
    ("ws-1", _message(source="human:a@b.c")),
])
def test_only_a_workers_progress_line_in_the_builders_workspace_is_sent_on(workspace, message):
    progress = SentProgress()
    forwarding = BuilderProgressForwarding(progress)
    sent = forwarding.forward_builder_progress("ws-1", _message(), url="http://cp.test/progress", key="builder-key",
                                               builder_workspace=lambda: "ws-1")
    assert progress.sent == [("http://cp.test/progress", "builder-key",
                              BuilderProgressLine(channel="channel/job-1", agent="builder-claude", text="วางแบบเสร็จ"))]
    assert sent == progress.sent[0][2]
    # Other status lines, chat lines, people, other Workspaces: nothing.
    assert forwarding.forward_builder_progress(workspace, message, url="http://cp.test/progress", key="builder-key",
                                               builder_workspace=lambda: "ws-1") is None
    assert len(progress.sent) == 1
