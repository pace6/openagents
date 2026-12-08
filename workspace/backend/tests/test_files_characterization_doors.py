"""The bot file tools through the Dots and Claude MCP doors, and the message-attachment
reads through the callers that run in production (#139 track B, push 1).

The Grok door is pinned in test_files_characterization_bots.py; Pixel Bot's
/v1/bot-tools shares call_run_tool with Claude MCP (map-files.md §1.5).
"""

import asyncio
import base64
import time

import pytest
from sqlalchemy import select

from app.models import CloudAgentConfig, EventRecord, FileRecord, WorkspaceMember
from app.services import cloud_agent, hermes_agent, push
from app.services.changbot_agent import CHANGBOT_PROVIDER
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.files_helpers import add_file, file_events, outside_world, row, store  # noqa: F401
from tests.test_assistant_notes import _agent, _inbox, _note, scene  # noqa: F401

# The hosted wake and the device push decide live in the assistant-note case;
# scene replaces them, so the real ones are put back (outside_world replaces the push transport).
_INVOKE_CLOUD_AGENTS = cloud_agent.invoke_cloud_agents
_FANOUT_FOR_EVENT = push.fanout_for_event


@pytest.fixture
def live_scene(scene, monkeypatch):
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", _INVOKE_CLOUD_AGENTS)
    monkeypatch.setattr(push, "fanout_for_event", _FANOUT_FOR_EVENT)
    return scene
from tests.test_bot_files import _said
from tests.test_bot_mcp import _run_token, _tool
from tests.test_dots import _add_dot, _call as _dot_call, _key as _dot_key, _setup as _dot_setup
from tests.test_grokbot import OWNER, _call as _grok_call, _team_role, session_secret  # noqa: F401

pytestmark = pytest.mark.smoke

SOMEONE = "human:someone@pace6.tech"


def _bot_files(db, ws, store):
    """q3 (public), salary (the owner's private) and board (someone else's private)."""
    return {
        "q3": add_file(db, ws, store, "Reports/q3.md", SOMEONE, "public", data=b"Revenue up 12%."),
        "salary": add_file(db, ws, store, "Reports/salary.md", f"human:{OWNER}", "private", data=b"Band C pays 80k."),
        "board": add_file(db, ws, store, "Reports/board.md", SOMEONE, "private", data=b"Raise in March."),
    }


def _changes(db, ws):
    return [(kind, source) for kind, source, _, _ in file_events(db, ws)]


# ---------------------------------------------------------------------------
# The four file tools through each door
# ---------------------------------------------------------------------------

def test_each_file_tool_answers_through_the_dots_door(client, workspace, db, store):
    _add_dot(client, workspace)
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace["id"],
                                                      WorkspaceMember.agent_name == "dot")).scalar_one()
    member.owner_email = OWNER
    db.commit()
    _team_role(db, workspace, OWNER, "member")
    ids = _bot_files(db, workspace, store)
    key = _dot_key(_dot_setup(client, workspace))

    def call(tool, **args):
        return _dot_call(client, key, tool, {"bot": "dot", **args})

    listed = call("workspace_list_files", folder="Reports")
    assert listed["isError"] is False
    assert "Reports/q3.md · text/markdown" in _said(listed) and ids["salary"] in _said(listed)
    assert "board" not in _said(listed)
    read = call("workspace_read_file", file_id=ids["salary"])
    assert (read["isError"], _said(read).splitlines()[1]) == (False, "Band C pays 80k.")
    assert call("workspace_read_file", file_id=ids["board"])["isError"] is True
    saved = call("workspace_upload_file", folder="Plans", create_folder=True, name="plan.md", text="Ship it.")
    assert saved["isError"] is False and _said(saved).startswith("Saved Plans/plan.md, 8 B, text/markdown: file_id ")
    plan = db.scalars(select(FileRecord).where(FileRecord.filename == "Plans/plan.md")).one()
    assert (plan.owner, plan.uploaded_by, plan.visibility, store.read(plan.storage_key)) == (
        "openagents:dot", "openagents:dot", "private", b"Ship it.")
    moved = call("workspace_manage_files", action="move", file_id=ids["q3"], to="Plans/")
    assert (moved["isError"], _said(moved)) == (False, "Moved Reports/q3.md to Plans/q3.md.")
    trashed = call("workspace_manage_files", action="trash", path="Plans")
    assert trashed["isError"] is False and row(db, ids["q3"]).status == "deleted"
    entry = _said(trashed).rsplit("trash_id ", 1)[1].split(" ", 1)[0]
    restored = call("workspace_manage_files", action="restore", trash_id=entry)
    assert restored["isError"] is False and row(db, ids["q3"]).status == "active"
    assert _changes(db, workspace) == [
        ("workspace.file.uploaded", "openagents:dot"),
        ("workspace.file.updated", "openagents:dot"),
        ("workspace.folder.deleted", "openagents:dot"),
        ("workspace.file.restored", "openagents:dot"),
    ]


def test_each_file_tool_answers_through_the_claude_mcp_door(client, workspace, db, monkeypatch, store):
    token, _ = _run_token(db, workspace, monkeypatch, client)
    ids = {r.filename: r.id for r in db.scalars(select(FileRecord)).all()}
    listed = _tool(client, token, "workspace_list_files", {"folder": "Reports"})
    assert listed["isError"] is False
    assert ids["Reports/salary.md"] in _said(listed) and ids["Reports/board.md"] not in _said(listed)
    read = _tool(client, token, "workspace_read_file", {"path": "Reports/salary.md"})
    assert (read["isError"], _said(read).splitlines()[1]) == (False, "Band C pays 80k.")
    saved = _tool(client, token, "workspace_upload_file",
                  {"folder": "Plans", "create_folder": True, "name": "plan.md", "text": "Ship it."})
    assert saved["isError"] is False
    # Asked in the room, the file is the room's people's, as one put into a thread on the web.
    plan = db.scalars(select(FileRecord).where(FileRecord.filename == "Plans/plan.md")).one()
    assert (plan.owner, plan.visibility, plan.channel_name) == ("openagents:grok", None, "general")
    made = _tool(client, token, "workspace_manage_files", {"action": "create_folder", "path": "Archive"})
    assert (made["isError"], _said(made)) == (False, "Made the folder Archive.")
    moved = _tool(client, token, "workspace_manage_files",
                  {"action": "move", "file_id": ids["Reports/q3.md"], "to": "Archive/"})
    assert moved["isError"] is False and row(db, ids["Reports/q3.md"]).filename == "Archive/q3.md"
    trashed = _tool(client, token, "workspace_manage_files", {"action": "trash", "file_id": ids["Reports/q3.md"]})
    assert trashed["isError"] is False
    entry = _said(trashed).rsplit("trash_id ", 1)[1].split(" ", 1)[0]
    restored = _tool(client, token, "workspace_manage_files", {"action": "restore", "trash_id": entry})
    assert restored["isError"] is False and row(db, ids["Reports/q3.md"]).status == "active"
    assert _changes(db, workspace) == [
        ("workspace.file.uploaded", "openagents:grok"),
        ("workspace.folder.created", "openagents:grok"),
        ("workspace.file.updated", "openagents:grok"),
        ("workspace.file.deleted", "openagents:grok"),
        ("workspace.file.restored", "openagents:grok"),
    ]


def test_an_ambiguous_bot_path_reads_one_of_the_records_it_names(client, workspace, db, monkeypatch, store):
    """Two active records at one path: the lookup takes the first match without an order
    (bot_files.find_file), so either may be read. Pinned as a set, not an order."""
    token, _ = _run_token(db, workspace, monkeypatch, client)
    add_file(db, workspace, store, "Reports/q3.md", SOMEONE, "public", data=b"Second copy.")
    read = _tool(client, token, "workspace_read_file", {"path": "Reports/q3.md"})
    assert read["isError"] is False
    assert _said(read).splitlines()[1] in {"Revenue up 12%.", "Second copy."}


# ---------------------------------------------------------------------------
# Message attachments, through the callers that run in production
# ---------------------------------------------------------------------------

def _six(db, ws, store, sender):
    """Six attached files: the third is someone else's private file, the sixth readable."""
    ids = []
    for i in range(6):
        visibility, owner = ("private", SOMEONE) if i == 2 else ("public", sender)
        ids.append(add_file(db, ws, store, f"n{i}.md", owner, visibility, data=f"text {i}".encode()))
    return ids


def _message(ws, source, files, *, target=None, bots=()):
    target = target or f"channel/{ws['channel']['name']}"
    return {"id": f"m-{time.time_ns()}", "type": "workspace.message.posted", "source": source, "target": target,
            "timestamp": int(time.time() * 1000), "visibility": "channel",
            "payload": {"content": "see these", "attachments": [{"fileId": f, "filename": f"sent-{i}.md"}
                                                               for i, f in enumerate(files)]},
            "metadata": {"target_agents": list(bots)}}


def _texts_in(note):
    return [line for line in note.splitlines() if line.startswith("--- ")]


def test_a_chat_bots_run_takes_the_first_five_attached_then_drops_what_the_sender_cannot_read(
        db, workspace, store, sign_in, monkeypatch):
    sign_in(workspace, "mia")
    files = _six(db, workspace, store, "human:mia@issue.test")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="helper", provider="openai",
                            model="test-model", api_key="test-key"))
    db.commit()
    asked = []

    async def completion(**kwargs):
        asked.append(kwargs["messages"])
        return "NO_REPLY"

    monkeypatch.setattr(cloud_agent, "chat_completion", completion)
    cloud_agent._run_cloud_invocation(workspace["id"], _message(workspace, "human:mia@issue.test", files,
                                                                bots=["helper"]))
    (messages,) = asked
    note = messages[-1]["content"]
    assert note.startswith("see these\n\nFiles attached to the message addressed to you.")
    # The unreadable third is dropped after the first five are taken, so the sixth never comes in.
    assert _texts_in(note) == [f"--- sent-{i}.md (text/markdown) ---" for i in (0, 1, 3, 4)]


def test_a_pixel_bots_run_gets_the_first_five_readable_files_and_their_note(
        db, workspace, store, sign_in, monkeypatch):
    sign_in(workspace, "mia")
    texts = _six(db, workspace, store, "human:mia@issue.test")
    photo = add_file(db, workspace, store, "lunch.png", "human:mia@issue.test", "public", data=b"\x89PNGxx",
                     content_type="image/png")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="pixa", provider=CHANGBOT_PROVIDER,
                            model="pixelbot", api_key="test-only"))
    db.commit()
    runs = []

    # The gateway's answers: it takes files, and nothing else is asked of it.
    async def gateway_capabilities(target):
        return {}

    async def takes_files(target):
        return {"max_bytes": 1024, "max_count": 5}

    async def run(target, text, session_key, event_id, notes):
        runs.append((text, target.run_files))
        return "NO_REPLY"

    monkeypatch.setattr(hermes_agent, "capabilities", gateway_capabilities)
    monkeypatch.setattr(hermes_agent, "files_capability", takes_files)
    monkeypatch.setattr(hermes_agent, "_run", run)
    cloud_agent._run_cloud_invocation(workspace["id"], _message(
        workspace, "human:mia@issue.test", [photo, *texts], bots=["pixa"]))
    ((text, sent),) = runs
    assert [(f["name"], base64.b64decode(f["data"])) for f in sent] == [("sent-0.md", b"\x89PNGxx")]
    # The photo went with the run; texts 0, 1 and 3 are read, the unreadable is dropped
    # inside the first five, and the fifth and sixth texts are past the limit.
    assert [line for line in text.splitlines() if line.startswith("--- ")] == [
        f"--- sent-{i}.md (text/markdown) ---" for i in (1, 2, 4)]


def test_a_bots_thread_lists_only_the_attached_files_the_sender_may_read(client, workspace, db, monkeypatch, store):
    from tests.test_bot_files import _setup_files

    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    wake = db.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                EventRecord.type == "workspace.message.posted")).one()
    files = [ids["q3"], ids["board"], ids["salary"]]
    wake.payload = {**wake.payload, "attachments": [{"fileId": f, "filename": f"a{i}.md"} for i, f in enumerate(files)]}
    db.commit()
    thread = _said(_grok_call(client, key, "workspace_read_thread", {"reference": ref}))
    listed = [line for line in thread.splitlines() if line.startswith("- a")]
    # The founder sent it: the public q3 and the founder's own salary; not someone else's board.
    assert listed == [f"- a0.md (text/markdown, 15 bytes), file_id: {ids['q3']}",
                      f"- a2.md (text/markdown, 16 bytes), file_id: {ids['salary']}"]


# ---------------------------------------------------------------------------
# An assistant note's reply: its owner must open every attachment
# ---------------------------------------------------------------------------

def test_an_assistant_note_reply_needs_attachments_its_owner_may_open(live_scene, client, db, store):
    scene = live_scene
    assert _note(client, scene).status_code == 200
    (note,) = _inbox(client, scene)
    theirs = add_file(db, {"id": scene.wid}, store, "theirs.md", "human:viewer@demo.test", "private")
    trashed = add_file(db, {"id": scene.wid}, store, "old.md", "human:owner@demo.test", "public", status="deleted")
    mine = add_file(db, {"id": scene.wid}, store, "mine.md", "human:owner@demo.test", "private")

    def reply(*file_ids):
        return client.post("/v1/events", headers=_agent(scene), json={
            "network": scene.wid, "type": "workspace.message.posted", "source": "openagents:connector",
            "target": note["target"], "payload": {"content": "here", "message_type": "chat",
                                                  "attachments": [{"fileId": f} for f in file_ids]}})

    for refused in ((mine, theirs), (trashed,), ("no-such-file",)):
        answer = reply(*refused)
        assert (answer.status_code, answer.json()) == (403, {"detail": "The recipient cannot open an attachment"})
    db.expire_all()
    assert db.scalars(select(EventRecord).where(EventRecord.target == "human:owner@demo.test")).all() == []
    delivered = reply(mine)
    assert delivered.status_code == 200, delivered.text
    assert delivered.json()["data"]["target"] == "human:owner@demo.test"
