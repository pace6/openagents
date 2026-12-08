"""Private note delivery using the HTTP endpoints and the actual EventStore."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import re
from threading import Barrier, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from app.boundary.bot_change_tools import call_file_tool
from app.boundary.bot_resource_access import attachments_for_post
from app.boundary.bot_tool_dispatch import call_context_tool
from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import Channel, ChannelMember, CloudAgentConfig, EventRecord, FileRecord, User, WorkspaceMember, WorkspaceMembership
from app.services import bot_rooms, cloud_agent, grokbot_agent, hermes_agent, virtual_rooms
from app.storage import LocalFileStore


class RedisRecords:
    def __init__(self, clock):
        self.clock = clock
        self.records = {}

    def get(self, key):
        found = self.records.get(key)
        return found[0] if found and self.clock[0] < found[1] else None

    def set(self, key, value, *, px, nx, xx):
        present = self.get(key) is not None
        if (present and nx) or (not present and xx):
            return False
        self.records[key] = (value, self.clock[0] + px)
        return True

    def delete(self, key):
        self.records.pop(key, None)


@pytest.fixture
def scene(monkeypatch, db, workspace):
    wid = workspace["id"]
    clock = [1_790_000_000_000]
    fake = RedisRecords(clock)
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: fake)
    monkeypatch.setattr(virtual_rooms, "now_ms", lambda: clock[0])
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "assistant-note-tests-only-secret")
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    push = Mock()
    monkeypatch.setattr("app.services.push.fanout_for_event", push)
    emitted = []
    monkeypatch.setattr("app.cache.publish_event", lambda topic, data: emitted.append((topic, json.loads(data))))
    owner = User(email="owner@demo.test")
    other = User(email="other@demo.test")
    viewer = User(email="viewer@demo.test")
    db.add_all([owner, other, viewer])
    db.flush()
    for person, role in ((owner, "member"), (other, "member"), (viewer, "viewer")):
        db.add(WorkspaceMembership(workspace_id=wid, user_id=person.id, role=role))
    channel = Channel(workspace_id=wid, name="pace6-room", title="Pace6", visibility="public", status="active")
    db.add(channel)
    db.flush()
    for bot, email, provider in (
        ("connector", owner.email, None), ("golf", owner.email, "dots"),
        ("grok", owner.email, "grokbot"), ("pixa", owner.email, "changbot"),
        ("image", owner.email, "openai"), ("elsewhere", other.email, None),
    ):
        db.add(WorkspaceMember(workspace_id=wid, agent_name=bot, owner_email=email,
                                display_name="Golf" if bot == "golf" else bot,
                               agent_type=f"cloud:{provider}" if provider else "codex",
                               request_approver_email=other.email))
        db.add(ChannelMember(channel_id=channel.id, agent_name=bot))
        if provider:
            db.add(CloudAgentConfig(workspace_id=wid, agent_name=bot, provider=provider, model=provider,
                                    api_key="test-only", status="active"))
    db.flush()
    history = [
        EventRecord(id=str(uuid4()), network_id=wid, source=f"human:{other.email}", type="workspace.message.posted",
                    target="channel/pace6-room", timestamp=clock[0] - 500 + index, visibility="channel",
                    payload={"content": f"Context {index}"}, metadata_={})
        for index in range(220)
    ]
    db.add_all(history)
    db.commit()
    def signed(email):
        token, _ = mint_workspace_session({"email": email})
        return {"Authorization": f"Bearer {token}"}

    return SimpleNamespace(wid=wid, clock=clock, redis=fake, wake=wake, push=push, emitted=emitted,
                           owner=signed(owner.email), other=signed(other.email), viewer=signed(viewer.email),
                            machine={"X-Workspace-Token": workspace["token"]}, anchor=history[22].id,
                            tail=history[-1].id)


def _note(client, scene, bot="connector", text="Edited note"):
    return client.post(f"/v1/events/{scene.anchor}/assistant", params={"network": scene.wid},
                       headers=scene.owner, json={"agent": bot, "note": text})


def _poll(client, scene, headers, **query):
    return client.get("/v1/events", params={"network": scene.wid, **query}, headers=headers)


def _inbox(client, scene, bot="connector"):
    return _poll(client, scene, _agent(scene, bot), target_agents=bot, after=scene.tail).json()["data"]["events"]


def _assignment(scene):
    return scene.wake.call_args.args[1]


def _agent(scene, name="connector"):
    return {**scene.machine, "X-Agent-Name": name}


def _chip(client, scene, bot="golf", headers=None):
    events = _poll(client, scene, headers or scene.owner, channel="pace6-room", limit=200).json()["data"]["events"]
    anchor = next(event for event in events if event["id"] == scene.anchor)
    return anchor["metadata"]["assistant_agents"][bot]


def _post(client, scene, target, text, key=None, kind="chat"):
    return client.post("/v1/events", headers=_agent(scene), json={
        "network": scene.wid, "type": "workspace.message.posted", "source": "openagents:connector",
        "target": target, "payload": {"content": text, "message_type": kind},
        **({"idempotency_key": key} if key else {}),
    })


def test_connector_reads_old_context_and_relays_once(scene, client, db):
    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    inbox = _inbox(client, scene)
    assert [row["id"] for row in inbox] == [note["id"]]
    room = note["target"].removeprefix("channel/")
    prior = _poll(client, scene, _agent(scene), channel=room, before=note["id"], limit=100).json()["data"]["events"]
    assert [row["payload"]["content"] for row in prior] == [f"Context {i}" for i in range(3, 33)]
    history = _poll(client, scene, _agent(scene), channel=room, limit=100).json()["data"]["events"]
    assert history[-1]["payload"]["content"] == "Edited note"
    assert _post(client, scene, note["target"], "private progress", kind="status").status_code == 200
    key = str(uuid4())
    reply = _post(client, scene, note["target"], "private answer", key)
    assert reply.status_code == 200, reply.text
    assert reply.json()["data"]["target"] == "human:owner@demo.test"
    assert reply.json()["data"]["metadata"]["in_reply_to"] == note["id"]
    scene.clock[0] += virtual_rooms.LIFETIME_MS
    assert _post(client, scene, note["target"], "private answer", key).json() == reply.json()
    assert _post(client, scene, note["target"], "late").status_code == 410
    assert scene.push.call_count == 1
    db.expire_all()
    rows = db.scalars(select(EventRecord).where(EventRecord.target == note["target"])).all()
    assert [row.id for row in rows] == [note["id"]]


def test_note_does_not_run_room_side_effects_or_leak(scene, client, db):
    preview = Mock()
    mention = Mock()
    monkey = pytest.MonkeyPatch()
    monkey.setattr("app.services.link_previews.first_link", preview)
    monkey.setattr("app.services.people_notify.notify_people_for_event", mention)
    try:
        assert _note(client, scene, "golf", "@other@demo.test https://example.test/").status_code == 200
    finally:
        monkey.undo()
    note = _assignment(scene)
    preview.assert_not_called()
    mention.assert_not_called()
    scene.push.assert_not_called()
    assert not any(data.get("id") == note["id"] for _, data in scene.emitted)
    from app.models import ApprovalRequest
    from app.services.event_store import EventStore, RawEventIds, Service

    assert db.scalar(select(ApprovalRequest)) is None
    assert EventStore(db, scene.wid, Service()).get_events(RawEventIds((note["id"],))) == {}
    for headers in (scene.owner, scene.other, _agent(scene, "grok")):
        poll = _poll(client, scene, headers, search="https://example.test/").json()["data"]
        assert not poll["events"]
        assert _poll(client, scene, headers, channel=note["target"][8:]).status_code == 404
        previews = client.get("/v1/events/latest-per-channel", params={"network": scene.wid}, headers=headers)
        assert note["target"][8:] not in previews.json()["data"]["channels"]
        discover = client.get("/v1/discover", params={"network": scene.wid}, headers=headers)
        assert note["target"] not in {channel["address"] for channel in discover.json()["data"]["channels"]}


def test_reserved_prefix_and_eligible_assistants(scene, client, db):
    choices = f"/v1/events/{scene.anchor}/assistant"
    q = {"network": scene.wid}
    assert [item["name"] for item in client.get(choices, params=q, headers=scene.owner).json()["data"]["bots"]] == [
        "connector", "golf", "grok", "pixa",
    ]
    assert _note(client, scene, "elsewhere").status_code == 403
    assert client.post(choices, params=q, headers=scene.viewer, json={"agent": "connector", "note": "note"}).status_code == 403
    reserved = virtual_rooms.PREFIX + "spoof"
    post = {"network": scene.wid, "source": "human:owner@demo.test", "type": "workspace.message.posted",
            "target": f"channel/{reserved}", "payload": {"content": "bad"}}
    assert client.post("/v1/events", headers=scene.owner, json=post).status_code == 403
    post.update(type="network.channel.create", target="core", payload={"name": reserved})
    assert client.post("/v1/events", headers=scene.owner, json=post).status_code == 403
    channel = db.scalar(select(Channel).where(Channel.workspace_id == scene.wid, Channel.name == "pace6-room"))
    channel.visibility = "private"
    channel.owner_email = "other@demo.test"
    db.commit()
    assert _note(client, scene).status_code == 404


def test_duplicate_guard_selects_original_message_for_postgres_update(scene, client, db, tmp_path):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import sessionmaker
    from app.database import get_db

    # The suite's in-memory database shares one connection. Give these HTTP
    # requests separate connections so their authentication reads cannot race.
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.sqlite'}")
    with db.get_bind().connect() as source, engine.connect() as destination:
        source.connection.driver_connection.backup(destination.connection.driver_connection)
    session_factory = sessionmaker(bind=engine, autoflush=False)

    def isolated_db():
        with session_factory() as session:
            yield session

    locks = []
    simultaneous = Barrier(2, timeout=5)
    row_lock = Lock()

    def capture(execution):
        statement = execution.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            locks.append(statement.compile(dialect=postgresql.dialect()))
            # SQLite ignores FOR UPDATE. Serialize only once both requests
            # have reached the locking query, as PostgreSQL would.
            simultaneous.wait()
            assert row_lock.acquire(timeout=5)
            execution.session.info["assistant_test_row_lock"] = True

    def release(session, transaction):
        if transaction.parent is None and session.info.pop("assistant_test_row_lock", False):
            row_lock.release()

    def attempt():
        return _note(TestClient(client.app), scene).status_code

    previous = client.app.dependency_overrides[get_db]
    client.app.dependency_overrides[get_db] = isolated_db
    event.listen(session_factory, "do_orm_execute", capture)
    event.listen(session_factory, "after_transaction_end", release)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(lambda _: attempt(), range(2))) == [200, 409]
    finally:
        event.remove(session_factory, "do_orm_execute", capture)
        event.remove(session_factory, "after_transaction_end", release)
        client.app.dependency_overrides[get_db] = previous
        engine.dispose()
    assert len(locks) == 2
    for query in locks:
        assert "FROM events" in str(query) and str(query).endswith("FOR UPDATE")
        assert {scene.anchor, scene.wid}.issubset(query.params.values())
    assert len(scene.redis.records) == 1


def test_unread_room_expiry_allows_retry_once_read_blocks_it(scene, client):
    assert _note(client, scene).status_code == 200
    assert _note(client, scene).status_code == 409
    choices = client.get(f"/v1/events/{scene.anchor}/assistant", params={"network": scene.wid}, headers=scene.owner)
    assert "connector" not in {bot["name"] for bot in choices.json()["data"]["bots"]}
    old = _assignment(scene)
    scene.clock[0] += virtual_rooms.LIFETIME_MS + 1
    assert not _inbox(client, scene)
    assert _note(client, scene).status_code == 200
    latest = _assignment(scene)
    assert latest["id"] != old["id"]
    assert _post(client, scene, old["target"], "Reply to expired attempt").status_code == 410
    scene.clock[0] += 30 * 60 * 1000
    events = _inbox(client, scene)
    assert [event["id"] for event in events] == [latest["id"]]
    scene.clock[0] += virtual_rooms.IDLE_MS + 1
    assert _post(client, scene, latest["target"], "late").status_code == 410
    assert _poll(client, scene, _agent(scene), channel=latest["target"][8:]).status_code == 404
    previews = client.get("/v1/events/latest-per-channel", params={"network": scene.wid}, headers=scene.owner)
    assert latest["target"][8:] not in previews.json()["data"]["channels"]
    assert _note(client, scene).status_code == 409
    assert _note(client, scene, "grok").status_code == 200


@pytest.mark.parametrize("bot", ["pixa", "golf", "grok", "connector"])
@pytest.mark.parametrize("text", ["NO_REPLY", "Useful answer"])
def test_each_provider_can_read_and_finish_without_duplicate(scene, client, db, bot, text):
    assert _note(client, scene, bot).status_code == 200
    note = _assignment(scene)
    expect_reply = text != "NO_REPLY"
    if bot == "connector":
        assert [event["id"] for event in _inbox(client, scene, bot)] == [note["id"]]
        reply = _post(client, scene, note["target"], text, str(uuid4()))
        assert reply.status_code == 200, reply.text
    else:
        context = cloud_agent._build_conversation_context(db, scene.wid, note["target"], bot, max_chars=12000)
        transcript = " ".join(row["content"] for row in context)
        assert "Context 22" in transcript
        if bot in ("golf", "grok"):
            fields = {"c": note["target"], "e": note["id"], "s": note["source"], "ts": note["timestamp"]}
            cfg = SimpleNamespace(workspace_id=scene.wid, agent_name=bot)
            read = asyncio.run(call_context_tool(db, "workspace_read_thread", cfg, fields, "owner@demo.test",
                                                 {"until_id": "not-in-this-thread"}))
            assert "Edited note" in read["content"][0]["text"]
            assert "not-in-this-thread" not in read["content"][0]["text"]
            posted = asyncio.run(grokbot_agent.post_text(
                db, cfg, fields, text if expect_reply else text + "\n", owner="owner@demo.test",
                read_attachments=attachments_for_post,
            ))
            assert not posted["isError"], posted
            if not expect_reply:
                assert posted["content"][0]["text"] == "Recorded that no reply was needed."
            assert asyncio.run(grokbot_agent._wait_for_wake(scene.wid, bot, fields))
        else:
            cfg = SimpleNamespace(agent_name=bot)
            target = SimpleNamespace(run_mcp=False)
            asyncio.run(hermes_agent.deliver_answer(db, scene.wid, note, cfg, 0, target, text, []))
            assert hermes_agent.answered_already(db, scene.wid, bot, note)
            asyncio.run(hermes_agent.deliver_answer(db, scene.wid, note, cfg, 0, target, text, []))
    dm = _poll(client, scene, scene.owner, conversation=f"human:owner@demo.test,openagents:{bot}").json()["data"]["events"]
    assert [item["payload"]["content"] for item in dm] == ([text] if expect_reply else [])
    assert scene.push.call_count == int(expect_reply)
    assert _note(client, scene, bot).status_code == 409


def test_pixel_bot_mcp_reply_excludes_a_second_final_answer(scene, client, db):
    assert _note(client, scene, "pixa").status_code == 200
    note = _assignment(scene)
    cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="pixa")
    fields = {"c": note["target"], "e": note["id"], "s": note["source"]}
    tool_reply = asyncio.run(grokbot_agent.post_text(db, cfg, fields, "Answer from the tool", owner="owner@demo.test",
                                                     read_attachments=attachments_for_post))
    assert not tool_reply["isError"], tool_reply
    asyncio.run(hermes_agent.deliver_answer(db, scene.wid, note, cfg, 0,
                                           SimpleNamespace(run_mcp=True), "Duplicate final", []))
    dm = _poll(client, scene, scene.owner,
               conversation="human:owner@demo.test,openagents:pixa").json()["data"]["events"]
    assert [item["payload"]["content"] for item in dm] == ["Answer from the tool"]
    assert scene.push.call_count == 1


@pytest.fixture
def local_files(monkeypatch, tmp_path):
    store = LocalFileStore(str(tmp_path))
    monkeypatch.setattr("app.storage.get_file_store", lambda: store)
    return store


def test_source_photo_opens_in_mcp_and_connector(scene, client, db, local_files):
    from PIL import Image

    contents = io.BytesIO()
    Image.new("RGB", (3, 2)).save(contents, "PNG")
    photo = contents.getvalue()
    file_id = str(uuid4())
    key = local_files.save(scene.wid, file_id, "photo.png", photo)
    db.add(FileRecord(id=file_id, workspace_id=scene.wid, filename="photo.png", size=len(photo),
                      content_type="image/png", storage_key=key, channel_name="pace6-room",
                      owner="human:other@demo.test", uploaded_by="human:other@demo.test"))
    source = db.get(EventRecord, scene.anchor)
    source.payload = {**source.payload, "attachments": [{"fileId": file_id, "filename": "photo.png"}]}
    db.commit()

    assert _note(client, scene, "golf").status_code == 200
    note = _assignment(scene)
    cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="golf")
    fields = {"c": note["target"], "e": note["id"], "s": note["source"], "ts": note["timestamp"]}
    room = bot_rooms.call(db, "workspace_read_room", cfg, fields,
                          {"room": note["target"][8:], "before": 1, "after": 1})
    transcript = room["content"][0]["text"]
    assert not room["isError"] and file_id in transcript
    assert "Context 21" in transcript and "Context 23" in transcript
    assert "Context 20" not in transcript and "Context 24" not in transcript
    result = asyncio.run(call_file_tool(db, "workspace_read_file", cfg, fields, {"file_id": file_id},
                                        owner_email="owner@demo.test"))
    assert base64.b64decode(result["content"][1]["data"]) == photo

    assert _note(client, scene, "connector").status_code == 200
    note = _assignment(scene)
    history = _poll(client, scene, _agent(scene), channel=note["target"][8:], before=note["id"]).json()["data"]["events"]
    assert next(row for row in history if row["id"] == scene.anchor)["payload"]["attachments"][0]["fileId"] == file_id
    assert client.get(f"/v1/files/{file_id}", headers=_agent(scene)).content == photo


@pytest.mark.parametrize("transport", ["base64", "from_url", "multipart", "mcp"])
@pytest.mark.parametrize("expired", [False, True], ids=["live", "expired-during-save"])
def test_virtual_upload_is_private_to_bot_and_owner(scene, client, db, local_files, monkeypatch, transport, expired):
    assert _note(client, scene, "golf" if transport == "mcp" else "connector").status_code == 200
    note = _assignment(scene)
    name = note["target"][8:]
    saved = []
    if expired:
        save = local_files.save

        def save_then_expire(*args):
            key = save(*args)
            saved.append(key)
            scene.clock[0] += virtual_rooms.LIFETIME_MS
            return key

        monkeypatch.setattr(local_files, "save", save_then_expire)
    if transport == "mcp":
        cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="golf")
        result = asyncio.run(call_file_tool(db, "workspace_upload_file", cfg, {"c": note["target"]},
                                            {"name": "note.txt", "text": "Private file", "visibility": "public"},
                                            owner_email="owner@demo.test"))
        assert result["isError"] == expired, result
        if expired:
            assert "Room no longer exists" in result["content"][0]["text"]
        file_id = db.scalar(select(FileRecord.id).where(FileRecord.workspace_id == scene.wid))
    else:
        fields = {"network": scene.wid, "source": "openagents:connector", "channel_name": name, "visibility": "public"}
        if transport == "multipart":
            upload = client.post("/v1/files", headers=_agent(scene), data=fields,
                                 files={"file": ("note.txt", b"Private file", "text/plain")})
        elif transport == "from_url":
            monkeypatch.setattr("app.infrastructure.file_download.fetch_url",
                                AsyncMock(return_value=(b"Private file", "text/plain", "note.txt")))
            upload = client.post("/v1/files/from_url", headers=_agent(scene),
                                 json={**fields, "url": "https://example.test/file", "post_to_channel": True})
            if not expired:
                assert upload.json()["data"]["posted_to_channel"]
                assert scene.push.call_count == 1
        else:
            upload = client.post("/v1/files/base64", headers=_agent(scene),
                                 json={**fields, "filename": "note.txt", "content_type": "text/plain",
                                       "content_base64": base64.b64encode(b"Private file").decode()})
        assert upload.status_code == (410 if expired else 200), upload.text
        file_id = None if expired else upload.json()["data"]["id"]
    if expired:
        assert db.scalar(select(FileRecord.id).where(FileRecord.workspace_id == scene.wid)) is None
        assert len(saved) == 1 and not local_files.exists(saved[0])
        scene.push.assert_not_called()
        return
    record = db.get(FileRecord, file_id)
    assert record.visibility == "private" and record.channel_name is None
    assert db.scalar(select(EventRecord.id).where(
        EventRecord.network_id == scene.wid, EventRecord.type == "workspace.file.uploaded",
    )) is None
    assert client.get(f"/v1/files/{file_id}", headers=scene.owner).content == b"Private file"
    assert client.get(f"/v1/files/{file_id}", headers=scene.other).status_code == 403


def test_virtual_state_is_read_from_redis_in_a_fresh_session(scene, client, monkeypatch):
    from functools import partial

    from app.business.agent_lifecycle import apply_presence_detail
    from app.services.people_notify import dm_session_id
    from tests.conftest import TestingSessionLocal

    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    name = note["target"][8:]
    # The app can start with a new Redis client and a fresh SQL session.
    persisted = RedisRecords(scene.clock)
    persisted.records = scene.redis.records.copy()
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: persisted)
    member = SimpleNamespace(workspace_id=scene.wid, agent_name="connector", agent_type="codex")
    resolve_room = partial(virtual_rooms.presence_room, scene.wid)
    apply_presence_detail(member, {"busy_channels": [name]}, resolve_room)
    assert member.busy_channels == [dm_session_id("human:owner@demo.test", "openagents:connector")]
    with TestingSessionLocal() as fresh:
        cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="connector")
        context = bot_rooms.read_assistant_room(fresh, cfg, name, {})
    assert "Edited note" in context
    scene.clock[0] += virtual_rooms.IDLE_MS + 1
    apply_presence_detail(member, {"busy_channels": [name]}, resolve_room)
    assert member.busy_channels == []


def test_public_chip_has_only_display_name_delivery_and_pending_deadline(scene, client, db):
    sent = _note(client, scene, "golf")
    pending = {"display_name": "Golf", "delivered": False,
               "pending_until": scene.clock[0] + virtual_rooms.LIFETIME_MS}
    assert sent.json()["data"]["assistant_agents"] == {"golf": pending}
    assert _chip(client, scene, headers=scene.other) == pending
    note = _assignment(scene)
    cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="golf")
    bot_rooms.read_assistant_room(db, cfg, note["target"][8:], {})
    delivered = {"display_name": "Golf", "delivered": True}
    assert _chip(client, scene, headers=scene.other) == delivered
    snapshots = [event["metadata"]["assistant_agents"] for _, event in scene.emitted if event.get("id") == scene.anchor]
    assert snapshots == [{"golf": pending}, {"golf": delivered}]


@pytest.mark.parametrize("outcome", ["completed", "failed", "timeout", "cancelled"])
def test_pixel_bot_confirms_only_successful_completion(scene, client, monkeypatch, outcome):
    from app.services import changbot_agent

    assert _note(client, scene, "pixa").status_code == 200
    note = _assignment(scene)
    target = hermes_agent.RunTarget("http://test.invalid", "test-only")
    monkeypatch.setattr(changbot_agent, "_pixelbot_target", lambda _: target)

    async def run(*_args):
        assert not _chip(client, scene, "pixa")["delivered"]
        assert _note(client, scene, "pixa").status_code == 409
        if outcome == "cancelled":
            raise asyncio.CancelledError
        if outcome in ("failed", "timeout"):
            raise hermes_agent.AgentRunError(outcome)
        return "NO_REPLY\n"

    monkeypatch.setattr(hermes_agent, "_run", run)
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cloud_agent._invoke_target(scene.wid, note, "pixa", 0))
    else:
        asyncio.run(cloud_agent._invoke_target(scene.wid, note, "pixa", 0))
    success = outcome == "completed"
    assert _chip(client, scene, "pixa")["delivered"] == success
    messages = _poll(client, scene, scene.owner,
                     conversation="human:owner@demo.test,openagents:pixa").json()["data"]["events"]
    if success:
        assert messages == []
        assert _note(client, scene, "pixa").status_code == 409
    else:
        assert len(messages) == 1
        assert messages[0]["payload"]["content"].startswith("[Error]")
        assert outcome in messages[0]["payload"]["content"].casefold()
        missed = _chip(client, scene, "pixa")
        assert missed["missed"] is True
        assert missed["pending_until"] > scene.clock[0]
        assert _note(client, scene, "pixa").status_code == 200
        assert _assignment(scene)["target"] != note["target"]
        retry = _chip(client, scene, "pixa")
        assert "missed" not in retry and retry["pending_until"] > missed["pending_until"]


def test_pixel_run_receives_only_original_files_the_bot_can_read(scene, client, db, local_files, monkeypatch):
    channel = db.scalar(select(Channel).where(Channel.workspace_id == scene.wid, Channel.name == "pace6-room"))
    channel.visibility = "private"
    channel.owner_email = "owner@demo.test"
    files = []
    for visibility, contents in [(None, b"allowed photo"), ("private", b"private photo")]:
        file_id = str(uuid4())
        filename = f"{visibility}.png"
        key = local_files.save(scene.wid, file_id, filename, contents)
        db.add(FileRecord(id=file_id, workspace_id=scene.wid, filename=filename, size=len(contents),
                          content_type="image/png", storage_key=key, visibility=visibility,
                          channel_name=channel.name if visibility is None else None,
                          owner="human:other@demo.test", uploaded_by="human:other@demo.test"))
        files.append({"fileId": file_id, "filename": filename})
    anchor = db.get(EventRecord, scene.anchor)
    anchor.payload = {**anchor.payload, "attachments": files}
    db.commit()
    assert _note(client, scene, "pixa").status_code == 200
    note = _assignment(scene)
    assert "attachments" not in note["payload"]
    target = hermes_agent.RunTarget("http://test.invalid", "test-only", files=True)
    cfg = SimpleNamespace(agent_name="pixa")
    monkeypatch.setattr(hermes_agent, "files_capability", AsyncMock(return_value={"max_bytes": 1024, "max_count": 2}))
    monkeypatch.setattr(hermes_agent, "_run", AsyncMock(return_value="NO_REPLY"))
    asyncio.run(hermes_agent.invoke_run_agent(db, scene.wid, note, cfg, 0, target))
    assert len(target.run_files) == 1
    assert base64.b64decode(target.run_files[0]["data"]) == b"allowed photo"
    assert "attachments" not in db.get(EventRecord, note["id"]).payload


def test_long_virtual_room_read_keeps_the_note_before_confirming(scene, client, db, monkeypatch):
    from app.config import config
    assert _note(client, scene, "golf", "Remember the whole note.").status_code == 200
    note = _assignment(scene)
    cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="golf")
    fields = {"c": note["target"], "e": note["id"], "s": note["source"]}
    assert not _chip(client, scene)["delivered"]
    monkeypatch.setattr(config, "BOT_READ_CHARS", 270)
    read = bot_rooms.call(db, "workspace_read_room", cfg, fields, {})
    text = read["content"][0]["text"]
    assert not read["isError"] and len(text) <= 270
    assert "Remember the whole note." in text and note["id"] in text
    assert "Cursor:" in text
    assert _chip(client, scene)["delivered"]


def test_virtual_room_tool_defaults_to_19_and_10_and_allows_100_each_way(scene, client, db):
    scene.anchor = db.scalar(select(EventRecord.id).where(
        EventRecord.network_id == scene.wid, EventRecord.target == "channel/pace6-room",
        EventRecord.payload["content"].as_string() == "Context 110",
    ))
    assert _note(client, scene, "golf").status_code == 200
    note = _assignment(scene)
    cfg = SimpleNamespace(workspace_id=scene.wid, agent_name="golf")
    fields = {"c": note["target"], "e": note["id"], "s": note["source"]}
    for args, expected in [({}, range(91, 121)), ({"before": 100, "after": 100}, range(10, 211)),
                           ({"before": 110, "after": 109}, range(10, 211))]:
        seen = []
        for _ in range(10):
            result = bot_rooms.call(db, "workspace_read_room", cfg, fields, args)
            assert not result["isError"], result
            text = result["content"][0]["text"]
            if not args.get("cursor"):
                assert "Edited note" in text and note["id"] in text
            seen.extend(map(int, re.findall(r"Context (\d+)", text)))
            cursor = re.search(r"^Cursor: (\S+)$", text, re.M)
            if not cursor:
                break
            args["cursor"] = cursor.group(1)
        assert sorted(seen) == list(expected)


def test_redis_outage_does_not_advance_inbox_past_virtual_note(scene, client, db, monkeypatch):
    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    normal = EventRecord(id=str(uuid4()), network_id=scene.wid, source="human:other@demo.test",
                         type="workspace.message.posted", target="channel/pace6-room",
                         timestamp=scene.clock[0] + 1, visibility="channel",
                         payload={"content": "Ordinary message"}, metadata_={"target_agents": ["connector"]})
    db.add(normal)
    db.commit()
    outage = Mock()
    outage.get.side_effect = RedisConnectionError("test Redis is down")
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: outage)
    failed = _poll(client, scene, _agent(scene), target_agents="connector", after=scene.tail)
    assert failed.status_code == 503 and "temporarily unavailable" in failed.text
    assert "next_cursor" not in failed.json()
    ordinary = _poll(client, scene, _agent(scene), target_agents="connector", after=scene.tail, channel="pace6-room")
    assert ordinary.status_code == 200
    assert [row["id"] for row in ordinary.json()["data"]["events"]] == [normal.id]
    assert _chip(client, scene, "connector")["delivered"] is False
    menu = client.get(f"/v1/events/{scene.anchor}/assistant", headers=scene.owner, params={"network": scene.wid})
    assert menu.status_code == 503 and "temporarily unavailable" in menu.text
    monkeypatch.setattr(grokbot_agent, "_REPLY_TIMEOUT", 0.02)
    monkeypatch.setattr(grokbot_agent, "_POLL_SECONDS", 0.001)
    assert not asyncio.run(grokbot_agent._wait_for_wake(
        scene.wid, "connector", {"c": note["target"], "e": note["id"], "s": note["source"], "ts": note["timestamp"]},
    ))
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: scene.redis)
    assert [row["id"] for row in _inbox(client, scene)] == [note["id"], normal.id]
    assert _chip(client, scene, "connector")["delivered"] is True


def test_inbox_commits_and_publishes_delivery_marks_for_the_whole_page(scene, client, db, monkeypatch):
    first_anchor = scene.anchor
    assert _note(client, scene).status_code == 200
    first = _assignment(scene)
    scene.anchor = scene.tail
    scene.clock[0] += 1
    assert _note(client, scene).status_code == 200
    second = _assignment(scene)
    first_room = first["target"].removeprefix("channel/")
    second_room = second["target"].removeprefix("channel/")
    second_slot = second_room.rsplit("-", 1)[0]
    original_get = scene.redis.get
    scheduled = []
    monkeypatch.setattr("app.read_composition._effects.submit", scheduled.append)
    second_checks = 0

    def fail_second(key):
        nonlocal second_checks
        if key.endswith(second_slot):
            second_checks += 1
            # The first lookup locates the source for lock ordering. Fail the
            # second note's delivery check after the first note was staged.
            if second_checks == 2:
                raise RedisConnectionError("second confirmation unavailable")
        return original_get(key)

    def delivered(anchor):
        return db.get(EventRecord, anchor).metadata_["assistant_agents"]["connector"]["delivered"]

    def published_anchors():
        return [event["id"] for topic, event in scene.emitted if topic.endswith(":events")
                and event["id"] in (first_anchor, scene.anchor)]

    scene.emitted.clear()
    with monkeypatch.context() as patch:
        patch.setattr(scene.redis, "get", fail_second)
        failed = _poll(client, scene, _agent(scene), target_agents="connector", after=scene.tail)
    assert failed.status_code == 503
    assert "next_cursor" not in failed.json()
    db.expire_all()
    assert not delivered(first_anchor) and not delivered(scene.anchor)
    assert published_anchors() == []
    assert scheduled == []
    assert virtual_rooms.find(scene.wid, first_room).touched is None
    assert virtual_rooms.find(scene.wid, second_room).touched is None

    scene.clock[0] += virtual_rooms.IDLE_MS + 1
    read = _poll(client, scene, _agent(scene), target_agents="connector", after=scene.tail)
    assert read.status_code == 200
    data = read.json()["data"]
    assert [row["id"] for row in data["events"]] == [first["id"], second["id"]]
    assert data["next_cursor"] == second["id"]
    db.expire_all()
    assert delivered(first_anchor) and delivered(scene.anchor)
    assert published_anchors() == []
    assert virtual_rooms.find(scene.wid, first_room).touched is None
    assert virtual_rooms.find(scene.wid, second_room).touched is None
    assert len(scheduled) == 1
    scheduled.pop()()
    assert virtual_rooms.find(scene.wid, first_room).touched == scene.clock[0]
    assert virtual_rooms.find(scene.wid, second_room).touched == scene.clock[0]
    assert published_anchors() == [first_anchor, scene.anchor]


def test_virtual_room_read_returns_503_on_failed_confirmation_and_404_on_expiry(scene, client, monkeypatch):
    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    channel = note["target"][8:]

    from app.services.event_store import EventStore
    confirm = EventStore.confirm_virtual_read

    def unavailable(store, *args, **kwargs):
        def fail_get(_key):
            raise RedisConnectionError("test Redis dropped during confirmation")

        with monkeypatch.context() as patch:
            patch.setattr(scene.redis, "get", fail_get)
            return confirm(store, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(EventStore, "confirm_virtual_read", unavailable)
        reply = _poll(client, scene, _agent(scene), channel=channel)
        assert reply.status_code == 503 and "temporarily unavailable" in reply.text
    assert _chip(client, scene, "connector")["delivered"] is False
    scene.clock[0] += virtual_rooms.LIFETIME_MS
    missing = _poll(client, scene, _agent(scene), channel=channel)
    assert missing.status_code == 404 and "Room not found" in missing.text


def test_virtual_room_only_schedules_delivery_for_the_page_with_the_note(scene, client, monkeypatch):
    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    channel = note["target"].removeprefix("channel/")
    scheduled = []
    monkeypatch.setattr("app.read_composition._effects.submit", scheduled.append)
    scene.emitted.clear()

    earlier = _poll(client, scene, _agent(scene), channel=channel, before=note["id"])
    assert earlier.status_code == 200
    assert all(row["id"] != note["id"] for row in earlier.json()["data"]["events"])
    assert not _chip(client, scene, "connector")["delivered"]
    assert not scheduled
    assert virtual_rooms.find(scene.wid, channel).touched is None

    page = _poll(client, scene, _agent(scene), channel=channel)
    assert page.status_code == 200
    assert any(row["id"] == note["id"] for row in page.json()["data"]["events"])
    assert _chip(client, scene, "connector")["delivered"]
    assert virtual_rooms.find(scene.wid, channel).touched is None
    assert not [event for _, event in scene.emitted if event.get("id") == scene.anchor]
    assert len(scheduled) == 1
    scheduled.pop()()
    assert virtual_rooms.find(scene.wid, channel).touched == scene.clock[0]
    assert len([event for _, event in scene.emitted if event.get("id") == scene.anchor]) == 1


def test_relay_commits_even_when_room_expires_during_staging(scene, client, monkeypatch, db):
    from sqlalchemy import event
    from app.services import message_staging

    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    stage_message = message_staging.stage_message

    async def expire_after_write(outgoing, workspace, session, **kwargs):
        committed = Mock()
        event.listen(session, "after_commit", committed)
        try:
            result = await stage_message(outgoing, workspace, session, **kwargs)
            committed.assert_not_called()
        finally:
            event.remove(session, "after_commit", committed)
        scene.clock[0] += virtual_rooms.LIFETIME_MS
        return result

    monkeypatch.setattr(message_staging, "stage_message", expire_after_write)
    first = _post(client, scene, note["target"], "DM delivered", str(uuid4()))
    assert first.status_code == 200, first.text
    assert db.get(EventRecord, first.json()["data"]["id"]).payload["content"] == "DM delivered"
    assert scene.push.call_count == 1
    assert _post(client, scene, note["target"], "Too late").status_code == 410
    assert scene.push.call_count == 1


def test_reserved_namespace_is_rejected_by_channel_model(scene):
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="Reserved room name") as error:
        Channel(workspace_id=scene.wid, name=virtual_rooms.PREFIX + "attempt")
    assert error.value.status_code == 403
    assert Channel(workspace_id=scene.wid, name="va-project").name == "va-project"


def test_virtual_upload_fetches_and_saves_before_locking_source(scene, client, local_files, monkeypatch):
    from sqlalchemy import event
    from tests.conftest import TestingSessionLocal

    assert _note(client, scene).status_code == 200
    note = _assignment(scene)
    order = []

    async def fetch(_url):
        order.append("fetch")
        return b"Private file", "text/plain", "note.txt"

    original_save = local_files.save

    def save(*args):
        order.append("save")
        return original_save(*args)

    def capture(execution):
        if getattr(execution.statement, "_for_update_arg", None) is not None:
            order.append("lock")

    monkeypatch.setattr("app.infrastructure.file_download.fetch_url", fetch)
    monkeypatch.setattr(local_files, "save", save)
    event.listen(TestingSessionLocal, "do_orm_execute", capture)
    try:
        upload = client.post("/v1/files/from_url", headers=_agent(scene), json={
            "network": scene.wid, "source": "openagents:connector", "channel_name": note["target"][8:],
            "url": "https://example.test/file",
        })
    finally:
        event.remove(TestingSessionLocal, "do_orm_execute", capture)
    assert upload.status_code == 200, upload.text
    assert order == ["fetch", "save", "lock"]
