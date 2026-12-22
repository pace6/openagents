"""Bots start actions themselves (#190): a direct message to anyone they may use, with no wake."""

import time
import uuid

import pytest
from sqlalchemy import select

from app.models import CloudAgentConfig, EventRecord, ResourceGrant, User, WorkspaceMember, WorkspaceMembership
from app.services import bot_issues, cloud_agent
from tests.test_grokbot import quiet_side_effects, session_secret  # noqa: F401  (autouse fixtures)
from tests.test_bot_routines import _mint, _pair, saved
from tests.characterization_helpers import sign_in  # noqa: F401  (fixture)

BOT = "erawan-ops"
ME = f"openagents:{BOT}"


@pytest.fixture
def runs(monkeypatch):
    """The hosted runs a post starts, in place of the runs themselves."""
    started = []

    class Now:
        def submit(self, run, workspace_id, snapshot):
            assert run is cloud_agent._run_cloud_invocation
            metadata = snapshot["metadata"]
            started.append((snapshot["target"], metadata["target_agents"], metadata["cloud_agent_depth"]))

    monkeypatch.setattr(cloud_agent, "_cloud_executor", Now())
    return started


@pytest.fixture
def paired(client, workspace, sign_in):  # noqa: F811
    owner = sign_in(workspace, "mia", role="admin")
    sign_in(workspace, "som")
    _, _, headers = _pair(client, workspace, owner, BOT)

    def call(tool, args=None, headers=headers):
        r = client.post("/v1/mcp/bot", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}})
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        return result["isError"], result["content"][0]["text"]

    call.headers, call.owner = headers, owner
    return call


def _bot(db, ws, name, owner="mia@issue.test", hosted=True):
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name=name, display_name=name.title(), owner_email=owner,
                           status="online", visibility="personal"))
    if hosted:
        db.add(CloudAgentConfig(workspace_id=ws["id"], agent_name=name, provider="openai", model="m", api_key="k"))
    db.commit()


def _id(db, email):
    return str(db.scalar(select(User.id).where(User.email == email)))


def _dms(db, source=ME):
    db.expire_all()
    return db.scalars(select(EventRecord).where(EventRecord.source == source, EventRecord.visibility == "direct")
                      .order_by(EventRecord.timestamp)).all()


def _say(db, ws, source, target, text):
    row = EventRecord(id=str(uuid.uuid4()), network_id=ws["id"], type="workspace.message.posted", source=source,
                      target=target, payload={"content": text, "message_type": "chat"}, metadata_={},
                      timestamp=int(time.time() * 1000), visibility="direct")
    db.add(row)
    db.commit()
    return row.id


def test_a_paired_bot_lists_people_by_name_and_id_without_an_email(db, workspace, paired):
    _bot(db, workspace, "golf")
    _bot(db, workspace, "secret", owner="som@issue.test")

    error, text = paired("workspace_list_people")

    assert not error
    assert f"- Som (id {_id(db, 'som@issue.test')})" in text and "- Golf (bot, id @golf)" in text
    assert "@issue.test" not in text and BOT not in text
    # Somebody else's private bot is not one this bot, or its owner, may use.
    assert "secret" not in text.lower()
    assert paired("workspace_post_message", {"person": "@secret", "text": "Hi"})[0]
    assert _dms(db) == []


def test_a_paired_bot_writes_to_a_person_by_name_and_by_id_once_per_key(db, workspace, paired):
    som = _id(db, "som@issue.test")
    assert paired("workspace_post_message", {"person": "Som", "text": "Morning", "key": "k1"}) == (
        False, f"Posted in your direct chat with Som (id {som}).")
    assert "not posted again" in paired("workspace_post_message", {"person": som, "text": "Morning", "key": "k1"})[1]

    (sent,) = _dms(db)
    assert (sent.target, sent.payload["content"]) == ("human:som@issue.test", "Morning")
    assert "in_reply_to" not in sent.metadata_


def test_a_name_two_people_have_is_refused_with_their_ids(db, workspace, paired):
    other = User(email="som2@issue.test", display_name="Som")
    db.add(other)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=other.id, role="member"))
    db.commit()

    error, text = paired("workspace_post_message", {"person": "Som", "text": "Morning"})

    assert error and _id(db, "som@issue.test") in text and str(other.id) in text
    assert _dms(db) == []


def test_a_bot_reads_and_answers_its_own_direct_chat_without_a_wake(db, workspace, paired):
    asked = _say(db, workspace, "human:som@issue.test", ME, "Is the backup fine?")
    _say(db, workspace, "human:som@issue.test", "human:mia@issue.test", "A private word with the owner")
    private = _say(db, workspace, "human:mia@issue.test", "openagents:golf", "For golf only")

    error, thread = paired("workspace_read_thread", {"person": "Som"})
    assert not error and "Is the backup fine?" in thread
    assert f'workspace_post_message with person "{_id(db, "som@issue.test")}"' in thread
    assert "private word" not in thread and "@issue.test" not in thread
    assert paired("workspace_post_reply", {"message": asked, "text": "It is."}) == (False, "Posted in the thread.")
    (sent,) = _dms(db)
    assert (sent.target, sent.metadata_["in_reply_to"]) == ("human:som@issue.test", asked)
    assert paired("workspace_read_thread", {"message": private})[0]


def test_naming_a_person_does_not_let_another_tool_act_for_them(paired):
    error, text = paired("workspace_list_issues", {"person": "Som"})
    assert error and "workspace_post_message" in text


def test_a_direct_message_to_a_hosted_bot_runs_it_and_its_answer_runs_the_asker(db, workspace, paired, runs):
    import asyncio

    _bot(db, workspace, "golf")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name=BOT, provider="openai", model="m", api_key="k"))
    db.commit()

    assert not paired("workspace_post_message", {"person": "@golf", "text": "What is the score?"})[0]
    assert runs == [("openagents:golf", ["golf"], 1)]
    (asked,) = _dms(db)
    asyncio.run(cloud_agent._post_response(db, workspace["id"], "openagents:golf", "golf", "Three under.", 1,
                                           in_reply_to=asked.id, trigger_source=ME))
    assert runs[1:] == [(ME, [BOT], 2)]


def test_two_bots_that_keep_writing_to_each_other_stop_waking_until_a_person_speaks(db, workspace, paired, runs):
    from app.business.hosted_runs import HostedLimits, hosted_targets

    _bot(db, workspace, "golf")
    for i in range(20):
        source, target = (ME, "openagents:golf") if i % 2 else ("openagents:golf", ME)
        _say(db, workspace, source, target, "Noted.")

    error, receipt = paired("workspace_post_message", {"person": "@golf", "text": "Noted."})
    assert not error and "did not wake Golf" in receipt
    assert runs == [("openagents:golf", ["__no_response__"], 1)]
    assert hosted_targets(runs[0][1], 1, None, HostedLimits(3, False, 0)) == []

    _say(db, workspace, "human:mia@issue.test", "openagents:golf", "Carry on")
    assert not paired("workspace_post_message", {"person": "@golf", "text": "Next"})[0]
    assert runs[1:] == [("openagents:golf", ["golf"], 1)]


def test_an_issue_goes_to_a_person_by_id(db, workspace, paired):
    som = _id(db, "som@issue.test")
    error, text = paired("workspace_create_issue", {"title": "Check the backup", "assignee": som})
    assert not error and "given to Som" in text
    assert "Check the backup" in paired("workspace_list_issues", {"assignee": som})[1]


def test_a_revoked_token_opens_no_tool_and_the_list_asks_for_no_bot_or_reference(client, workspace, paired):
    listed = client.post("/v1/mcp/bot", headers=paired.headers,
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
    tools = {tool["name"]: tool["inputSchema"] for tool in listed}
    assert {"workspace_list_people", "workspace_list_rooms", "workspace_post_message", "workspace_read_thread"} <= set(tools)
    assert "workspace_ack" not in tools
    assert not any({"bot", "reference"} & set(schema["properties"]) for schema in tools.values())

    assert client.delete("/v1/bot/me", headers=paired.headers).status_code == 200
    error, text = paired("workspace_list_people")
    assert error and "revoked" in text


def test_a_run_of_ours_starts_a_direct_message_with_its_depth(db, workspace, paired, runs):
    _bot(db, workspace, "golf")
    _bot(db, workspace, "nok")
    nok = db.scalar(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "nok"))
    token = bot_issues.run_reference(nok, f"channel/{workspace['channel']['name']}", "human:mia@issue.test", "evt", 2)

    assert not paired("workspace_post_message", {"person": "@golf", "text": "Look"},
                      headers={"Authorization": f"Bearer {token}"})[0]
    assert runs == [("openagents:golf", ["golf"], 3)]
    assert [row.target for row in _dms(db, "openagents:nok")] == ["openagents:golf"]
    # Its depth is past the limit, so golf does not run, and the receipt says so.
    assert "did not wake Golf" in paired("workspace_post_message", {"person": "@golf", "text": "Look again"},
                                         headers={"Authorization": f"Bearer {token}"})[1]


@pytest.mark.parametrize("removed", [True, False])
def test_a_name_paired_by_another_owner_opens_none_of_the_earlier_bots_chats(client, db, workspace, paired, sign_in,  # noqa: F811
                                                                              removed):
    old = _say(db, workspace, "human:som@issue.test", ME, "For the first owner's bot")
    assert "first owner" in paired("workspace_read_thread", {"person": "Som"})[1]
    assert client.delete("/v1/bot/me", headers=paired.headers).status_code == 200
    if removed:
        db.delete(db.get(WorkspaceMember, (workspace["id"], BOT)))
        db.commit()
    time.sleep(0.01)
    _, _, headers = _pair(client, workspace, sign_in(workspace, "ned", role="admin"), BOT)

    error, thread = paired("workspace_read_thread", {"person": "Som"}, headers=headers)
    assert not error and "first owner" not in thread
    assert "first owner" not in paired("workspace_read_thread", {"person": "Som", "until_id": old}, headers=headers)[1]
    assert paired("workspace_read_thread", {"message": old}, headers=headers)[0]
    assert paired("workspace_post_reply", {"message": old, "text": "Hi"}, headers=headers)[0]
    _say(db, workspace, "human:som@issue.test", ME, "For the new one")
    assert "For the new one" in paired("workspace_read_thread", {"person": "Som"}, headers=headers)[1]


def test_the_same_owner_pairing_again_keeps_the_bots_chats(client, db, workspace, paired):
    _say(db, workspace, "human:som@issue.test", ME, "Still here?")
    assert client.delete("/v1/bot/me", headers=paired.headers).status_code == 200
    time.sleep(0.01)
    _, _, headers = _pair(client, workspace, paired.owner, BOT)
    assert "Still here?" in paired("workspace_read_thread", {"person": "Som"}, headers=headers)[1]


def test_a_bot_it_may_only_see_is_neither_listed_nor_run(db, workspace, paired, runs):
    _bot(db, workspace, "secret", owner="som@issue.test")
    asked = _say(db, workspace, "openagents:secret", ME, "Anyone there?")
    for rights, usable in ((["read"], False), (["read", "act"], True)):
        db.query(ResourceGrant).delete()
        db.add(ResourceGrant(workspace_id=workspace["id"], resource_kind="agent", resource_id="secret",
                             grantee_kind="human", grantee_id="mia@issue.test", rights=rights))
        db.commit()
        assert ("@secret" in paired("workspace_list_people")[1]) is usable
        assert paired("workspace_post_message", {"person": "@secret", "text": "Hi"})[0] is not usable
        assert paired("workspace_post_reply", {"message": asked, "text": "Yes"})[0] is not usable
        assert bool(runs) is usable


def test_a_request_held_for_approval_is_not_shown_or_answered_until_approved(db, workspace, paired, runs):
    from app.models import ApprovalRequest

    _bot(db, workspace, "golf")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name=BOT, provider="openai", model="m", api_key="k"))
    db.get(WorkspaceMember, (workspace["id"], "golf")).request_approver_email = "mia@issue.test"
    db.commit()

    error, receipt = paired("workspace_post_message", {"person": "@golf", "text": "Wipe the disk"})
    assert not error and "waits for a person's approval" in receipt
    assert runs == [("openagents:golf", ["__no_response__"], 1)]
    assert "Wipe the disk (Waiting for a person's approval" in paired("workspace_read_thread", {"person": "@golf"})[1]

    # golf's own view of the same chat.
    from app.boundary.bot_post_tools import resolve_free_context
    from app.boundary.bot_tool_dispatch import _read_thread
    from app.business.bot_posts import BotPostReceipt
    from app.business.bot_tools import BotToolActor
    golf = BotToolActor("golf", workspace["id"], "golf", "mia@issue.test")
    held = next(row for row in _dms(db) if row.payload.get("message_type") == "chat")

    def seen():
        found = resolve_free_context(db, golf, "workspace_read_thread", {"person": f"@{BOT}"})
        return _read_thread(db, *found, {})

    assert "Wipe the disk" not in seen() and "Waiting for a person's approval" in seen()
    assert isinstance(resolve_free_context(db, golf, "workspace_read_thread", {"message": held.id}), BotPostReceipt)
    db.scalar(select(ApprovalRequest)).status = "approved"
    db.commit()
    assert "Wipe the disk" in seen()


def test_an_answer_to_a_bot_with_an_approver_asks_for_no_approval_and_runs_nothing(db, workspace, paired, runs):
    from app.models import ApprovalRequest

    _bot(db, workspace, "golf")
    db.get(WorkspaceMember, (workspace["id"], "golf")).request_approver_email = "mia@issue.test"
    db.commit()
    asked = _say(db, workspace, "openagents:golf", ME, "Is the backup fine?")

    assert not paired("workspace_post_reply", {"message": asked, "text": "It is."})[0]
    assert db.scalar(select(ApprovalRequest)) is None
    (sent,) = _dms(db)
    assert sent.metadata_["target_agents"] == ["__no_response__"]


def test_no_address_shows_in_a_name(db, workspace, paired):
    db.scalar(select(User).where(User.email == "som@issue.test")).display_name = "som@issue.test"
    db.commit()
    text = paired("workspace_list_people")[1]
    assert f"- som (id {_id(db, 'som@issue.test')})" in text and "@issue.test" not in text


def test_the_way_to_write_to_a_bot_names_it_even_when_a_person_has_that_name(db, workspace, paired, runs):
    _bot(db, workspace, "som")
    _, thread = paired("workspace_read_thread", {"person": "@som"})
    assert 'workspace_post_message with person "@som"' in thread
    assert not paired("workspace_post_message", {"person": "@som", "text": "Hi"})[0]


def test_a_bot_given_to_another_owner_opens_only_the_chats_from_then_on(client, db, workspace, paired, sign_in):  # noqa: F811
    _say(db, workspace, "human:som@issue.test", ME, "For the first owner's bot")
    ned = sign_in(workspace, "ned", role="admin")
    time.sleep(0.01)

    def give(owner, by=paired.owner):
        r = client.patch(f"/v1/workspaces/{workspace['id']}/members/{BOT}", json={"owner_email": owner},
                         headers=by)
        assert r.status_code == 200, r.text
        db.expire_all()

    give("mia@issue.test")
    assert "first owner" in paired("workspace_read_thread", {"person": "Som"})[1]
    give("ned@issue.test")
    assert "first owner" not in paired("workspace_read_thread", {"person": "Som"})[1]
    _say(db, workspace, "human:som@issue.test", ME, "For Ned's bot")
    assert "For Ned's bot" in paired("workspace_read_thread", {"person": "Som"})[1]
    time.sleep(0.01)

    # Unowned, then claimed: what was said in between is not the claimer's either.
    give("", by=ned)
    _say(db, workspace, "human:som@issue.test", ME, "For nobody's bot")
    time.sleep(0.01)
    give("mia@issue.test")
    thread = paired("workspace_read_thread", {"person": "Som"})[1]
    assert "Ned's bot" not in thread and "nobody's bot" not in thread


def test_a_bot_that_took_a_name_keeps_its_own_chats_when_it_pairs_again(client, db, workspace, paired, sign_in):  # noqa: F811
    ned = sign_in(workspace, "ned", role="admin")
    _say(db, workspace, "human:som@issue.test", ME, "For Mia's bot")

    def again(owner, headers):
        assert client.delete("/v1/bot/me", headers=headers).status_code == 200
        time.sleep(0.01)
        return _pair(client, workspace, owner, BOT)[2]

    headers = again(ned, paired.headers)
    _say(db, workspace, "human:som@issue.test", ME, "For Ned's bot")
    for _ in range(2):
        headers = again(ned, headers)
        thread = paired("workspace_read_thread", {"person": "Som"}, headers=headers)[1]
        assert "For Ned's bot" in thread and "For Mia's bot" not in thread

    code = saved(_mint(client, workspace, ned, reconnect=BOT))["code"]
    done = saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": BOT}))
    headers = {"Authorization": f"Bearer {done['token']}"}
    assert "For Ned's bot" in paired("workspace_read_thread", {"person": "Som"}, headers=headers)[1]

    # Back to Mia: neither Ned's chats nor, since the name was Ned's meanwhile, the ones from before.
    headers = again(paired.owner, headers)
    assert "For Ned's bot" not in paired("workspace_read_thread", {"person": "Som"}, headers=headers)[1]
