"""Bots that bring their own routines: pair with a code, declare routines, report runs into the team's room."""

from datetime import datetime, timedelta, timezone

from app.models import BotPairingCodeRecord, ChannelMember, Channel, CloudAgentConfig, EventRecord, WorkspaceMember
from tests.characterization_helpers import saved, sign_in  # noqa: F401  (fixture)


def _room(ws):
    return ws["channel"]["name"]


def _mint(client, ws, headers, **body):
    return client.post(f"/v1/workspaces/{ws['id']}/bot-pairing-codes", headers=headers,
                       json=body or {"room": _room(ws)})


def _pair(client, ws, headers, name="erawan-ops"):
    code = saved(_mint(client, ws, headers))["code"]
    done = saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": name,
                                                       "display_name": "Erawan OPS"}))
    return code, done, {"Authorization": f"Bearer {done['token']}"}


def _routine(key, name="Daily check", cron="0 9 * * *"):
    return {"key": key, "name": name, "what": "Check the apps", "schedule": {"cron": cron, "timezone": "Asia/Bangkok"}}


def _due():
    return datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc).isoformat()


def test_a_paired_bot_reports_a_run_into_the_room_without_waking_anyone(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    code, done, bot = _pair(client, workspace, owner)

    assert done["token"].startswith("pbt_")
    assert done["room"]["name"] == _room(workspace)
    status = saved(client.get(f"/v1/workspaces/{workspace['id']}/bot-pairing-codes/{code}", headers=owner))
    assert status["redeemed"] and status["agentName"] == "erawan-ops"
    member = db.get(WorkspaceMember, (workspace["id"], "erawan-ops"))
    assert member is not None and member.owner_email == "mia@issue.test"

    declared = saved(client.put("/v1/bot/routines", headers=bot,
                                json={"routines": [_routine("daily"), _routine("weekly", "Weekly", "0 9 * * 1")]}))
    # Declared at pairing: the team took them into the room it paired from.
    assert [(r["key"], r["taken"], r["room"]) for r in declared["routines"]] == [
        ("daily", True, _room(workspace)), ("weekly", True, _room(workspace))]

    report = {"routine": "daily", "run_id": "r1", "due_at": _due(), "status": "ok", "summary": "3 apps fine",
              "message": "All 3 apps are up."}
    run = saved(client.post("/v1/bot/runs", headers=bot, json=report))
    again = saved(client.post("/v1/bot/runs", headers=bot, json=report))
    assert again["id"] == run["id"] and again["messageId"] == run["messageId"]

    db.expire_all()
    posted = db.get(EventRecord, run["messageId"])
    assert posted.source == "openagents:erawan-ops"
    assert posted.target == f"channel/{_room(workspace)}"
    assert posted.metadata_["target_agents"] == ["__no_response__"]
    assert db.query(EventRecord).filter(EventRecord.source == "openagents:erawan-ops").count() == 1

    bots = saved(client.get("/v1/bot-routines", headers=owner, params={"network": workspace["id"]}))["bots"]
    assert bots[0]["agentName"] == "erawan-ops"
    daily = next(r for r in bots[0]["routines"] if r["key"] == "daily")
    assert daily["lastRun"]["status"] == "ok" and daily["lastRun"]["summary"] == "3 apps fine"


def test_the_team_leaves_a_routine_and_a_later_one_waits(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))

    left = saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                              params={"network": workspace["id"]}, json={"taken": False}))
    assert left["taken"] is False
    refused = client.post("/v1/bot/runs", headers=bot, json={"routine": "daily", "run_id": "r1", "due_at": _due(),
                                                              "status": "ok", "message": "hello"})
    assert refused.status_code == 409 and refused.json()["data"]["error"] == "not_taken"

    later = saved(client.put("/v1/bot/routines", headers=bot,
                             json={"routines": [_routine("daily"), _routine("new-one")]}))["routines"]
    assert {r["key"]: (r["taken"], r["decided"]) for r in later} == {"daily": (False, True), "new-one": (False, False)}

    # Leaving a routine out retires it; the team no longer sees it.
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("new-one")]}))
    bots = saved(client.get("/v1/bot-routines", headers=owner, params={"network": workspace["id"]}))["bots"]
    assert [r["key"] for r in bots[0]["routines"]] == ["new-one"]


def test_taking_a_routine_into_another_room_adds_the_bot_there(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))
    other = Channel(workspace_id=workspace["id"], name="ops-room", title="Ops")
    db.add(other)
    db.commit()

    moved = saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                               params={"network": workspace["id"]}, json={"taken": True, "room": "ops-room"}))
    assert moved["room"] == "ops-room"
    db.expire_all()
    assert db.get(ChannelMember, (other.id, "erawan-ops")) is not None
    me = saved(client.get("/v1/bot/me", headers=bot))
    assert {r["name"] for r in me["rooms"]} == {_room(workspace), "ops-room"}


def test_a_bot_paired_without_a_room_joins_the_team_and_its_routines_wait(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    code = saved(_mint(client, workspace, owner, room=None))["code"]
    done = saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops",
                                                       "display_name": "Erawan OPS"}))
    assert done["room"] is None
    bot = {"Authorization": f"Bearer {done['token']}"}
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")) is not None
    assert saved(client.get("/v1/bot/me", headers=bot))["rooms"] == []

    # Nothing is taken for the team: each routine waits until somebody takes it into a room.
    declared = saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))
    assert [(r["key"], r["taken"], r["decided"], r["room"]) for r in declared["routines"]] == [
        ("daily", False, False, None)]
    roomless = client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                            params={"network": workspace["id"]}, json={"taken": True})
    assert roomless.status_code == 400
    taken = saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                               params={"network": workspace["id"]}, json={"taken": True, "room": _room(workspace)}))
    assert taken["taken"] is True and taken["room"] == _room(workspace)
    assert [r["name"] for r in saved(client.get("/v1/bot/me", headers=bot))["rooms"]] == [_room(workspace)]


def test_a_code_works_once_and_not_after_it_expires(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    code, _, _ = _pair(client, workspace, owner)
    used = client.post("/v1/bots/redeem", json={"code": code, "agent_name": "other-bot"})
    assert used.status_code == 409 and used.json()["data"]["error"] == "used_code"

    fresh = saved(_mint(client, workspace, owner))["code"]
    row = db.get(BotPairingCodeRecord, fresh.replace("-", ""))
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    expired = client.post("/v1/bots/redeem", json={"code": fresh, "agent_name": "other-bot"})
    assert expired.status_code == 410

    taken = client.post("/v1/bots/redeem", json={"code": saved(_mint(client, workspace, owner))["code"],
                                                 "agent_name": "agent-alpha"})
    assert taken.status_code == 409 and taken.json()["data"]["error"] == "name_taken"


def test_reconnect_keeps_the_bot_and_retires_its_old_token(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, old = _pair(client, workspace, owner)
    code = saved(_mint(client, workspace, owner, reconnect="erawan-ops"))["code"]
    wrong = client.post("/v1/bots/redeem", json={"code": code, "agent_name": "someone-else"})
    assert wrong.status_code == 409 and wrong.json()["data"] == {"error": "wrong_bot", "agent_name": "erawan-ops"}
    fresh = saved(client.post("/v1/bots/redeem", json={"code": saved(_mint(client, workspace, owner,
                                                                          reconnect="erawan-ops"))["code"],
                                                        "agent_name": "erawan-ops"}))
    assert client.get("/v1/bot/me", headers=old).status_code == 401
    assert saved(client.get("/v1/bot/me", headers={"Authorization": f"Bearer {fresh['token']}"}))["agentName"] == "erawan-ops"


def test_only_its_owner_or_an_admin_changes_it_and_disconnect_ends_the_token(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="member")
    other = sign_in(workspace, "leo", role="member")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))

    refused = client.patch("/v1/bot-routines/erawan-ops/daily", headers=other,
                           params={"network": workspace["id"]}, json={"taken": False})
    assert refused.status_code == 403
    assert client.get("/v1/bot/me", headers={"Authorization": "Bearer " + workspace["token"]}).status_code == 401
    assert client.get("/v1/bot-routines", params={"network": workspace["id"]}).status_code == 401

    saved(client.delete("/v1/bot-links/erawan-ops", headers=owner, params={"network": workspace["id"]}))
    gone = client.get("/v1/bot/me", headers=bot)
    assert gone.status_code == 401 and gone.json()["data"]["error"] == "revoked"
    db.expire_all()
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")).status == "offline"


def test_an_agent_already_here_pairs_by_reconnecting(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="erawan-ops", display_name="Erawan OPS",
                           owner_email="mia@issue.test", role="member", agent_type="cloud:erawanops", status="online"))
    db.commit()
    assert _mint(client, workspace, owner, reconnect="nobody-here").status_code == 404
    code = saved(_mint(client, workspace, owner, reconnect="erawan-ops", room=_room(workspace)))["code"]
    done = saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops"}))
    assert done["room"]["name"] == _room(workspace)
    bot = {"Authorization": f"Bearer {done['token']}"}
    declared = saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))
    assert declared["routines"][0]["taken"] is True
    db.expire_all()
    # It keeps its kind: the cloud agent's settings are not touched.
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")).agent_type == "cloud:erawanops"


def test_a_disconnected_bot_pairs_again_with_a_new_code(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, old = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=old, json={"routines": [_routine("daily")]}))
    saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner, params={"network": workspace["id"]},
                       json={"taken": False}))
    saved(client.delete("/v1/bot-links/erawan-ops", headers=owner, params={"network": workspace["id"]}))

    _, _, bot = _pair(client, workspace, owner)
    assert client.get("/v1/bot/me", headers=old).status_code == 401
    # Its routines come back as the team left them.
    again = saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))
    assert again["routines"][0]["taken"] is False


def _ops_door(monkeypatch, refuse=None):
    """Erawan's door for Erawan OPS, as the Workspace probes an answer key (services/changbot_agent.py)."""
    seen = []

    async def probe(key):
        seen.append(key)
        return refuse
    monkeypatch.setattr("app.services.changbot_agent.probe_ops", probe)
    return seen


def _answer_config(db, workspace):
    db.expire_all()
    return db.query(CloudAgentConfig).filter_by(workspace_id=workspace["id"], agent_name="erawan-ops").one_or_none()


def test_a_bot_that_brings_its_answer_key_answers_in_rooms_like_one_added_with_it(client, db, workspace, sign_in,
                                                                                  monkeypatch):
    seen = _ops_door(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    code = saved(_mint(client, workspace, owner))["code"]
    saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops",
                                               "display_name": "Erawan OPS", "answer_key": "eops_one"}))
    assert seen == ["eops_one"]
    config = _answer_config(db, workspace)
    assert (config.provider, config.model, config.api_key, config.status) == (
        "erawanops", "erawanops", "eops_one", "active")
    member = db.get(WorkspaceMember, (workspace["id"], "erawan-ops"))
    assert (member.agent_type, member.status) == ("cloud:erawanops", "online")

    # Disconnected, it neither reports nor answers.
    saved(client.delete("/v1/bot-links/erawan-ops", headers=owner, params={"network": workspace["id"]}))
    assert _answer_config(db, workspace).status == "disabled"
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")).status == "offline"

    # Paired again with a new key, it answers with that one.
    code = saved(_mint(client, workspace, owner))["code"]
    saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops", "answer_key": "eops_two"}))
    config = _answer_config(db, workspace)
    assert (config.api_key, config.status) == ("eops_two", "active")
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")).status == "online"


def test_a_refused_answer_key_pairs_nothing_and_leaves_the_code(client, db, workspace, sign_in, monkeypatch):
    _ops_door(monkeypatch, refuse="Erawan OPS did not take this key")
    owner = sign_in(workspace, "mia", role="admin")
    code = saved(_mint(client, workspace, owner))["code"]
    refused = client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops", "answer_key": "eops_x"})
    assert refused.status_code == 400 and refused.json()["data"]["error"] == "answer_key_refused"
    assert db.get(WorkspaceMember, (workspace["id"], "erawan-ops")) is None

    _ops_door(monkeypatch)
    saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops", "answer_key": "eops_x"}))
    assert _answer_config(db, workspace).status == "active"


def test_reconnecting_an_agent_added_with_a_key_disconnects_its_answering_too(client, db, workspace, sign_in,
                                                                               monkeypatch):
    _ops_door(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="erawan-ops", display_name="Erawan OPS",
                           owner_email="mia@issue.test", role="member", agent_type="cloud:erawanops", status="online"))
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="erawan-ops", provider="erawanops",
                            model="erawanops", category="chat", api_key="eops_pasted"))
    db.commit()
    code = saved(_mint(client, workspace, owner, reconnect="erawan-ops", room=_room(workspace)))["code"]
    done = saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops"}))
    assert _answer_config(db, workspace).api_key == "eops_pasted"

    saved(client.delete("/v1/bot/me", headers={"Authorization": f"Bearer {done['token']}"}))
    assert _answer_config(db, workspace).status == "disabled"

    code = saved(_mint(client, workspace, owner, reconnect="erawan-ops"))["code"]
    saved(client.post("/v1/bots/redeem", json={"code": code, "agent_name": "erawan-ops"}))
    config = _answer_config(db, workspace)
    assert (config.api_key, config.status) == ("eops_pasted", "active")


def test_a_removed_agent_frees_its_name_for_pairing(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="erawan-ops", display_name="Erawan OPS",
                           owner_email="leo@issue.test", role="member", agent_type="cloud:erawanops", status="removed"))
    db.commit()
    _pair(client, workspace, owner)
    db.expire_all()
    member = db.get(WorkspaceMember, (workspace["id"], "erawan-ops"))
    assert (member.status, member.agent_type, member.owner_email) == ("online", "bot:linked", "mia@issue.test")
