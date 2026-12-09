"""Regression coverage for cloud-agent replies in direct messages."""

import asyncio
from threading import Event
import types
import uuid

import anyio
import httpx
import pytest
from app.models import CloudAgentConfig, EventRecord, FileRecord
from app.services import cloud_agent
from app.services.cloud_agent import _build_conversation_context
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

HUMAN = "human:user"
AGENT = "openagents:test1"
CHANNEL = "channel/general"


def _event(
    workspace_id,
    source,
    target,
    timestamp,
    content,
    *,
    visibility="direct",
    event_id=None,
):
    return EventRecord(
        id=event_id or str(uuid.uuid4()),
        network_id=workspace_id,
        type="workspace.message.posted",
        source=source,
        target=target,
        payload={"content": content, "message_type": "chat"},
        metadata_={},
        timestamp=timestamp,
        visibility=visibility,
    )


def _cloud_config(name="test1", category="chat"):
    return types.SimpleNamespace(
        agent_name=name,
        provider="openai",
        model="test-model",
        api_key="test-key",
        base_url=None,
        system_prompt=None,
        max_tokens=32,
        category=category,
    )


def _quiet_cloud_side_effects(monkeypatch):
    """Keep post-response assertions local to the event pipeline."""
    import app.services.integrations as integrations
    import app.services.push as push
    from app.read_composition import WatchFollowUpRunner
    import app.services.workflow as workflow

    monkeypatch.setattr(push, "deliver_room_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(workflow, "advance_workflow", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(integrations, "relay_for_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(WatchFollowUpRunner, "wake_watchers", lambda *_args, **_kwargs: None)


@pytest.mark.liveness
def test_persons_dm_does_not_hold_a_request_worker_during_hosted_bot_run(
    integration_app, workspace, db, monkeypatch,
):
    _quiet_cloud_side_effects(monkeypatch)
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-alpha",
                            provider="openai", model="test-model", api_key="test-key"))
    db.commit()

    async def check():
        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        routed = []

        def run_bot(workspace_id, snapshot):
            targets = snapshot["metadata"]["target_agents"]
            if "agent-alpha" in targets:
                routed.append((workspace_id, targets))
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)

        monkeypatch.setattr(cloud_agent, "_run_cloud_invocation", run_bot)
        transport = httpx.ASGITransport(app=integration_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            post = asyncio.create_task(client.post("/v1/events", json={
                "type": "workspace.message.posted", "source": "human:test@example.com",
                "target": "openagents:agent-alpha", "payload": {"content": "Hello"},
                "visibility": "direct", "network": workspace["id"],
            }, headers={"X-Workspace-Token": workspace["token"]}))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                assert routed == [(workspace["id"], ["agent-alpha"])]
                assert not post.done()
                assert limiter.borrowed_tokens == 0
                probe = await asyncio.wait_for(client.get("/v1/events/delivery-capabilities"), timeout=5)
                assert probe.status_code == 200
            finally:
                release.set()
                limiter.total_tokens = original_tokens
                response = await asyncio.wait_for(post, timeout=5)
            assert response.status_code == 200, response.text

    asyncio.run(check())


def test_rejected_hosted_dm_keeps_the_callers_staged_attachment(workspace, db, monkeypatch):
    from dataclasses import replace

    from openagents.core.onm_mods import EventRejected

    from app.database import SessionLocal
    from app.infrastructure.postgres.direct_messages import PostgresDirectMessageContext

    file = FileRecord(workspace_id=workspace["id"], filename="generated.png", size=10,
                      storage_key="generated-key", uploaded_by=AGENT)
    db.add(file)
    db.flush()
    file_id = file.id
    staged_id = str(uuid.uuid4())

    async def reject(self, message, stage_card, after_commit):
        stage_card(replace(message, id=staged_id))
        raise EventRejected("workspace", "test rejection after append")

    monkeypatch.setattr(PostgresDirectMessageContext, "gate", reject)
    asyncio.run(cloud_agent._post_response(db, workspace["id"], AGENT, "test1", "Reply",
                                          depth=0, trigger_source=HUMAN))

    assert db.get(FileRecord, file_id) is file
    assert db.get(EventRecord, staged_id) is None
    with SessionLocal() as observer:
        assert observer.get(FileRecord, file_id) is None
    db.commit()
    with SessionLocal() as observer:
        assert observer.get(FileRecord, file_id) is not None
        assert observer.get(EventRecord, staged_id) is None


def test_chat_dm_reply_round_trips_through_dm_poll(client, workspace, db, monkeypatch):
    """A real cloud chat invocation must produce a reply visible to DM poll."""
    _quiet_cloud_side_effects(monkeypatch)

    trigger_id = "dm-trigger"
    db.add(
        _event(
            workspace["id"],
            HUMAN,
            AGENT,
            100,
            "hello test1",
            event_id=trigger_id,
        )
    )
    db.commit()

    async def fake_chat_completion(**_kwargs):
        return "reply from test1"

    monkeypatch.setattr(cloud_agent, "chat_completion", fake_chat_completion)
    asyncio.run(
        cloud_agent._invoke_chat_agent(
            db,
            workspace["id"],
            {
                "id": trigger_id,
                "source": HUMAN,
                "target": AGENT,
                "payload": {"content": "hello test1", "message_type": "chat"},
                "timestamp": 100,
            },
            _cloud_config(),
            depth=0,
        )
    )

    response = client.get(
        "/v1/events",
        params={
            "network": workspace["id"],
            "conversation": f"{HUMAN},{AGENT}",
            "type": "workspace.message.posted",
            "sort": "asc",
        },
        headers={"X-Workspace-Token": workspace["token"]},
    )
    assert response.status_code == 200, response.text
    events = response.json()["data"]["events"]
    assert [(e["source"], e["target"], e["visibility"]) for e in events] == [
        (HUMAN, AGENT, "direct"),
        (AGENT, HUMAN, "direct"),
    ]


def test_dm_history_is_bidirectional_and_isolated(db, workspace):
    """DM context contains only the direct pair, in causal order."""
    rows = [
        _event(workspace["id"], HUMAN, AGENT, 1, "inbound"),
        _event(workspace["id"], AGENT, HUMAN, 2, "outbound"),
        _event(workspace["id"], "human:other", AGENT, 3, "other inbound"),
        _event(workspace["id"], HUMAN, "openagents:other", 4, "other outbound"),
        _event(workspace["id"], HUMAN, AGENT, 5, "channel-shaped", visibility="channel"),
        _event(workspace["id"], HUMAN, CHANNEL, 6, "normal channel", visibility="channel"),
    ]
    db.add_all(rows)
    db.commit()

    messages = _build_conversation_context(
        db,
        workspace["id"],
        AGENT,
        "test1",
        conversation_source=HUMAN,
        before_timestamp=100,
    )

    assert [message["content"] for message in messages] == ["inbound", "outbound"]


def test_dm_history_without_counterpart_fails_closed(db, workspace):
    """An address target without its source must not broaden history."""
    db.add(_event(workspace["id"], HUMAN, AGENT, 1, "must not leak"))
    db.commit()

    assert (
        _build_conversation_context(
            db,
            workspace["id"],
            AGENT,
            "test1",
            before_timestamp=100,
        )
        == []
    )


def test_channel_history_keeps_existing_target_semantics(db, workspace):
    db.add_all(
        [
            _event(workspace["id"], HUMAN, CHANNEL, 1, "channel inbound", visibility="channel"),
            _event(workspace["id"], AGENT, CHANNEL, 2, "channel reply", visibility="channel"),
        ]
    )
    db.commit()

    messages = _build_conversation_context(
        db,
        workspace["id"],
        CHANNEL,
        "test1",
        before_timestamp=100,
    )

    assert [message["content"] for message in messages] == [
        "channel inbound",
        "channel reply",
    ]


@pytest.mark.parametrize(
    ("target", "source", "expected_target", "expected_visibility"),
    [
        (AGENT, HUMAN, HUMAN, "direct"),
        (CHANNEL, HUMAN, CHANNEL, "channel"),
    ],
)
def test_post_response_routes_dm_and_channel_separately(
    db,
    workspace,
    monkeypatch,
    target,
    source,
    expected_target,
    expected_visibility,
):
    _quiet_cloud_side_effects(monkeypatch)

    asyncio.run(
        cloud_agent._post_response(
            db,
            workspace["id"],
            target,
            "test1",
            "response",
            depth=0,
            trigger_source=source,
        )
    )

    row = db.execute(
        select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.source == AGENT,
            EventRecord.payload["content"].as_string() == "response",
        )
    ).scalar_one()
    assert row.target == expected_target
    assert row.visibility == expected_visibility


@pytest.mark.parametrize(
    "source, expected_targets",
    [
        # A DM reply to another agent is stored but must not wake it, or the
        # two agents answer each other forever (node agents don't carry
        # cloud_agent_depth, so the depth cap never fires).
        ("openagents:peer-agent", ["__no_response__"]),
        # A DM reply to a human is unaffected: routing gives it the sentinel.
        (HUMAN, ["__no_response__"]),
    ],
)
def test_dm_reply_never_wakes_the_counterpart_agent(db, workspace, monkeypatch, source, expected_targets):
    _quiet_cloud_side_effects(monkeypatch)

    asyncio.run(
        cloud_agent._post_response(
            db,
            workspace["id"],
            AGENT,
            "test1",
            "loop guard",
            depth=0,
            trigger_source=source,
        )
    )

    row = db.execute(
        select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.source == AGENT,
            EventRecord.payload["content"].as_string() == "loop guard",
        )
    ).scalar_one()
    assert row.target == source
    assert row.visibility == "direct"
    assert (row.metadata_ or {}).get("target_agents") == expected_targets


def test_error_response_uses_dm_counterpart(db, workspace, monkeypatch):
    _quiet_cloud_side_effects(monkeypatch)
    monkeypatch.setattr(cloud_agent, "SessionLocal", sessionmaker(bind=db.get_bind()))

    asyncio.run(
        cloud_agent._post_error_message(
            workspace["id"],
            {"source": HUMAN, "target": AGENT},
            "test1",
            "provider failed",
        )
    )

    row = db.execute(
        select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.source == AGENT,
        )
    ).scalar_one()
    assert row.target == HUMAN
    assert row.visibility == "direct"


@pytest.mark.parametrize("kind", ["assistant", "image", "audio"])
def test_other_cloud_invocations_forward_dm_source(monkeypatch, db, workspace, kind):
    """Every cloud response-producing path must carry the trigger source."""
    captured = {}

    async def fake_post_response(*_args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cloud_agent, "_post_response", fake_post_response)
    event_data = {
        "id": "dm-trigger",
        "source": HUMAN,
        "target": AGENT,
        "payload": {"content": "make something", "message_type": "chat"},
        "timestamp": 100,
    }
    config = _cloud_config(category="image" if kind == "image" else "chat")

    if kind == "assistant":
        from app.services import yumi
        # The server records who the assistant works for (see POST /v1/events).
        event_data["metadata"] = {"acting_for": "user@example.com"}

        async def fake_tools(**_kwargs):
            return {"role": "assistant", "content": "assistant reply"}

        async def no_context(*_args, **_kwargs):
            return ""

        async def no_members(*_args, **_kwargs):
            return []

        monkeypatch.setattr(cloud_agent, "chat_completion_tools", fake_tools)
        monkeypatch.setattr(yumi, "resolve_model", lambda _cfg: "test-model")
        monkeypatch.setattr(yumi, "resolve_credentials", lambda _cfg: ("test-key", None))
        monkeypatch.setattr(yumi, "workspace_state_summary", no_context)
        monkeypatch.setattr(yumi, "thread_context", no_context)
        monkeypatch.setattr(yumi, "workspace_member_names", no_members)
        monkeypatch.setattr(yumi, "build_tools", lambda: [])
        asyncio.run(
            cloud_agent._invoke_assistant_agent(
                db,
                workspace["id"],
                event_data,
                config,
                depth=0,
            )
        )
    elif kind == "image":

        async def fake_prompt(*_args, **_kwargs):
            return "image prompt"

        async def fake_image(**_kwargs):
            return b"image", "png"

        async def fake_upload(*_args, **_kwargs):
            return "file-id"

        monkeypatch.setattr(cloud_agent, "_compose_image_prompt", fake_prompt)
        monkeypatch.setattr(cloud_agent, "image_generation", fake_image)
        monkeypatch.setattr(cloud_agent, "_upload_image", fake_upload)
        asyncio.run(
            cloud_agent._invoke_image_agent(
                db,
                workspace["id"],
                event_data,
                config,
            )
        )
    else:

        async def fake_audio(**_kwargs):
            return b"audio", "mp3"

        async def fake_upload(*_args, **_kwargs):
            return "file-id"

        monkeypatch.setattr(cloud_agent, "audio_generation", fake_audio)
        monkeypatch.setattr(cloud_agent, "_upload_image", fake_upload)
        asyncio.run(
            cloud_agent._invoke_audio_agent(
                db,
                workspace["id"],
                event_data,
                config,
            )
        )

    assert captured["trigger_source"] == HUMAN
