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


def test_a_routine_reports_to_the_choosers_own_direct_message(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))

    mine = saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                              params={"network": workspace["id"]}, json={"taken": True, "dm": True}))
    assert mine["taken"] is True and mine["room"] is None and mine["dmOf"] == "mia@issue.test"
    seen = saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))["routines"]
    assert (seen[0]["taken"], seen[0]["direct"], seen[0]["room"]) == (True, True, None)

    run = saved(client.post("/v1/bot/runs", headers=bot, json={"routine": "daily", "run_id": "r1", "due_at": _due(),
                                                                "status": "ok", "message": "All fine."}))
    db.expire_all()
    posted = db.get(EventRecord, run["messageId"])
    assert posted.source == "openagents:erawan-ops"
    assert posted.target == "human:mia@issue.test"
    assert posted.visibility == "direct"
    assert posted.metadata_["target_agents"] == ["__no_response__"]

    # Back to a room: the room shows again and the bot reports there.
    back = saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=owner,
                              params={"network": workspace["id"]}, json={"taken": True, "room": _room(workspace)}))
    assert back["room"] == _room(workspace) and back["dmOf"] is None


def test_a_direct_message_routine_waits_again_once_its_person_leaves(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    other = sign_in(workspace, "noa", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/routines", headers=bot, json={"routines": [_routine("daily")]}))
    saved(client.patch("/v1/bot-routines/erawan-ops/daily", headers=other,
                       params={"network": workspace["id"]}, json={"taken": True, "dm": True}))

    from app.models import User, WorkspaceMembership
    noa = db.query(User).filter(User.email == "noa@issue.test").one()
    db.query(WorkspaceMembership).filter(WorkspaceMembership.user_id == noa.id).delete()
    db.commit()

    refused = client.post("/v1/bot/runs", headers=bot, json={"routine": "daily", "run_id": "r1", "due_at": _due(),
                                                              "status": "ok", "message": "hello"})
    assert refused.status_code == 409 and refused.json()["data"]["error"] == "not_taken"
    bots = saved(client.get("/v1/bot-routines", headers=owner, params={"network": workspace["id"]}))["bots"]
    daily = bots[0]["routines"][0]
    assert (daily["taken"], daily["room"], daily["dmOf"], daily["pending"]) == (False, None, None, True)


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



def test_removing_a_paired_agent_takes_its_link_and_token_with_it(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    # The agent is removed by a door that knows nothing of bot links (Manage Agents, the network).
    db.delete(db.get(WorkspaceMember, (workspace["id"], "erawan-ops")))
    db.commit()

    listed = saved(client.get("/v1/bot-routines", headers=owner, params={"network": workspace["id"]}))
    assert listed["bots"] == []
    gone = client.get("/v1/bot/me", headers=bot)
    assert gone.status_code == 401 and gone.json()["data"]["error"] == "revoked"
    # Its name pairs again with an ordinary code, as a disconnected bot's does.
    _pair(client, workspace, owner)
    listed = saved(client.get("/v1/bot-routines", headers=owner, params={"network": workspace["id"]}))
    assert [b["agentName"] for b in listed["bots"] if b["connected"]] == ["erawan-ops"]

# ── bot sources: connect Erawan once, then pair the bots the team ticks ─────

class _FakeSource:
    """A source's door as the Workspace sees it (infrastructure/bot_source_door.py)."""

    def __init__(self, refuse=None, pair_error=None):
        self.bots_seen, self.paired, self.refuse, self.pair_error = [], [], refuse, pair_error

    def install(self, monkeypatch):
        from app.business.bot_routines import SourceBot, SourceDoorError
        from app.infrastructure.bot_source_door import HttpBotSourceDoor
        fake = self

        def bots(_self, root_url, key):
            fake.bots_seen.append((root_url, key))
            if fake.refuse:
                raise SourceDoorError(401, fake.refuse)
            return [SourceBot("erawan-ops", "Erawan OPS", "Looks after Erawan Cloud", "cloud", True, True),
                    SourceBot("erawan-template-check", "Erawan Template Check", "Checks templates", "local", False)]

        def pair(_self, root_url, key, agent_name, code):
            if fake.pair_error:
                raise SourceDoorError(*fake.pair_error)
            fake.paired.append((agent_name, code))
            return False  # the source redeems it later (202)

        monkeypatch.setattr(HttpBotSourceDoor, "bots", bots)
        monkeypatch.setattr(HttpBotSourceDoor, "pair", pair)
        return self


def _connect_source(client, ws, headers):
    code = saved(_mint(client, ws, headers, source=True))["code"]
    done = saved(client.post("/v1/bot-sources/redeem", json={
        "code": code, "name": "Erawan", "root_url": "https://ops.example.test/v1/", "key": "esrc_one"}))
    # The source lists its connected places by name.
    assert done["workspace"]["id"] == ws["id"] and done["workspace"]["name"]
    return code, done["source"]["id"]


def test_a_source_connects_once_with_its_own_code_and_lists_its_bots(client, db, workspace, sign_in, monkeypatch):
    door = _FakeSource().install(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    code, source_id = _connect_source(client, workspace, owner)

    assert door.bots_seen == [("https://ops.example.test/v1", "esrc_one")]
    assert saved(client.get(f"/v1/workspaces/{workspace['id']}/bot-pairing-codes/{code}", headers=owner))["redeemed"]
    listed = saved(client.get("/v1/bot-sources", headers=owner, params={"network": workspace["id"]}))["sources"]
    assert [(s["id"], s["name"]) for s in listed] == [(source_id, "Erawan")]
    assert "esrc_one" not in str(listed)
    bots = saved(client.get(f"/v1/bot-sources/{source_id}/bots", headers=owner,
                            params={"network": workspace["id"]}))["bots"]
    assert [(b["agentName"], b["runs"], b["online"]) for b in bots] == [
        ("erawan-ops", "cloud", True), ("erawan-template-check", "local", False)]

    # A source's code pairs no bot, and a bot's code connects no source.
    other = saved(_mint(client, workspace, owner, source=True))["code"]
    as_bot = client.post("/v1/bots/redeem", json={"code": other, "agent_name": "erawan-ops"})
    assert as_bot.status_code == 404 and as_bot.json()["data"]["error"] == "invalid_code"
    bot_code = saved(_mint(client, workspace, owner, room=None))["code"]
    as_source = client.post("/v1/bot-sources/redeem", json={"code": bot_code, "name": "Erawan",
                                                             "root_url": "https://x.test", "key": "k"})
    assert as_source.status_code == 404


def test_a_source_whose_list_refuses_its_key_is_not_kept(client, db, workspace, sign_in, monkeypatch):
    _FakeSource(refuse="unknown key").install(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    code = saved(_mint(client, workspace, owner, source=True))["code"]
    refused = client.post("/v1/bot-sources/redeem", json={"code": code, "name": "Erawan",
                                                           "root_url": "https://ops.example.test/v1", "key": "bad"})
    assert refused.status_code == 400 and refused.json()["data"]["error"] == "source_refused"
    assert saved(client.get("/v1/bot-sources", headers=owner, params={"network": workspace["id"]}))["sources"] == []
    assert not saved(client.get(f"/v1/workspaces/{workspace['id']}/bot-pairing-codes/{code}",
                                headers=owner))["redeemed"]


def test_ticking_a_source_bot_hands_the_source_a_code_it_pairs_with(client, db, workspace, sign_in, monkeypatch):
    door = _FakeSource().install(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    _, source_id = _connect_source(client, workspace, owner)
    params = {"network": workspace["id"]}

    asked = saved(client.post(f"/v1/bot-sources/{source_id}/bots/erawan-template-check/pair", headers=owner,
                              params=params))
    assert asked["paired"] is False and door.paired == [("erawan-template-check", asked["code"])]
    # The source redeems the code as any bot does.
    saved(client.post("/v1/bots/redeem", json={"code": door.paired[0][1], "agent_name": "erawan-template-check",
                                               "display_name": "Erawan Template Check"}))
    bots = saved(client.get("/v1/bot-routines", headers=owner, params=params))["bots"]
    assert [(b["agentName"], b["ownerEmail"]) for b in bots] == [("erawan-template-check", "mia@issue.test")]

    # A bot linked already needs no code.
    again = saved(client.post(f"/v1/bot-sources/{source_id}/bots/erawan-template-check/pair", headers=owner,
                              params=params))
    assert again["paired"] is True and len(door.paired) == 1

    # An agent already here under that name (a connector's) is paired by reconnecting, keeping its kind.
    saved(client.post(f"/v1/bot-sources/{source_id}/bots/agent-alpha/pair", headers=owner, params=params))
    wrong = client.post("/v1/bots/redeem", json={"code": door.paired[-1][1], "agent_name": "someone-else"})
    assert wrong.json()["data"] == {"error": "wrong_bot", "agent_name": "agent-alpha"}


def test_a_source_refusing_a_pair_says_why_and_disconnecting_it_keeps_its_bots(client, db, workspace, sign_in,
                                                                              monkeypatch):
    door = _FakeSource(pair_error=(409, "เครื่องของบอทยังไม่ได้เชื่อม", "offline")).install(monkeypatch)
    owner = sign_in(workspace, "mia", role="admin")
    _, source_id = _connect_source(client, workspace, owner)
    params = {"network": workspace["id"]}
    refused = client.post(f"/v1/bot-sources/{source_id}/bots/erawan-ops/pair", headers=owner, params=params)
    assert refused.status_code == 409 and refused.json()["data"]["error"] == "offline"
    assert "เครื่องของบอทยังไม่ได้เชื่อม" in refused.json()["message"]

    door.pair_error = None
    _pair(client, workspace, owner)  # erawan-ops paired with an ordinary code meanwhile
    other = sign_in(workspace, "ben")
    assert client.delete(f"/v1/bot-sources/{source_id}", headers=other, params=params).status_code == 403
    saved(client.delete(f"/v1/bot-sources/{source_id}", headers=owner, params=params))
    assert saved(client.get("/v1/bot-sources", headers=owner, params=params))["sources"] == []
    assert client.get(f"/v1/bot-sources/{source_id}/bots", headers=owner, params=params).status_code == 404
    assert [b["connected"] for b in saved(client.get("/v1/bot-routines", headers=owner, params=params))["bots"]] == [True]


def test_a_paired_bot_sends_a_message_to_whoever_paired_it_or_a_room_it_is_in(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)

    # No room: the direct message of the person who paired it, once per ref.
    sent = saved(client.post("/v1/bot/messages", headers=bot, json={"text": "A deploy was refused.", "ref": "gate-1"}))
    again = saved(client.post("/v1/bot/messages", headers=bot, json={"text": "A deploy was refused.", "ref": "gate-1"}))
    assert sent["dmOf"] == "mia@issue.test" and sent["room"] is None
    assert again["messageId"] == sent["messageId"]
    db.expire_all()
    posted = db.get(EventRecord, sent["messageId"])
    assert posted.source == "openagents:erawan-ops"
    assert posted.target == "human:mia@issue.test" and posted.visibility == "direct"
    assert posted.metadata_["target_agents"] == ["__no_response__"]

    # A room the bot is in.
    there = saved(client.post("/v1/bot/messages", headers=bot, json={"text": "Hello room.", "room": _room(workspace)}))
    assert there["room"] == _room(workspace) and there["dmOf"] is None
    db.expire_all()
    assert db.get(EventRecord, there["messageId"]).target == f"channel/{_room(workspace)}"


def test_a_bot_cannot_send_into_a_room_it_was_not_brought_into(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    refused = client.post("/v1/bot/messages", headers=bot, json={"text": "hi", "room": "somewhere-else"})
    assert refused.status_code == 403
    assert client.post("/v1/bot/messages", headers=bot, json={"text": "  "}).status_code == 400
    assert client.post("/v1/bot/messages", json={"text": "hi"}).status_code == 401


def _notice(key, name="Deploy refused", loud=False):
    return {"key": key, "name": name, "what": "A deploy the gate refused", "loud": loud}


def test_a_bot_declares_notices_that_reach_whoever_paired_it_until_the_team_chooses(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    params = {"network": workspace["id"]}

    declared = saved(client.put("/v1/bot/notices", headers=bot,
                                json={"notices": [_notice("alert", "System trouble", loud=True), _notice("deploy")]}))
    assert [(n["key"], n["taken"], n["direct"], n["decided"]) for n in declared["notices"]] == [
        ("alert", True, True, False), ("deploy", True, True, False)]

    sent = saved(client.post("/v1/bot/messages", headers=bot,
                             json={"text": "Deploy refused\nacme: strange image", "notice": "deploy", "ref": "d-1"}))
    again = saved(client.post("/v1/bot/messages", headers=bot,
                              json={"text": "Deploy refused\nacme: strange image", "notice": "deploy", "ref": "d-1"}))
    assert sent["dmOf"] == "mia@issue.test" and sent["notice"] == "deploy" and again["messageId"] == sent["messageId"]
    db.expire_all()
    assert db.get(EventRecord, sent["messageId"]).target == "human:mia@issue.test"

    bots = saved(client.get("/v1/bot-routines", headers=owner, params=params))["bots"]
    notices = {n["key"]: n for n in bots[0]["notices"]}
    assert [n["key"] for n in bots[0]["notices"]] == ["alert", "deploy"]
    assert notices["alert"]["loud"] is True and notices["alert"]["pending"] is True
    assert notices["deploy"]["dmOf"] == "mia@issue.test" and notices["deploy"]["lastSent"]["summary"] == "Deploy refused"
    listed = saved(client.get("/v1/bot-notices/erawan-ops/deploy/sent", headers=owner, params=params))["sent"]
    assert [s["ref"] for s in listed] == ["d-1"]

    # The team sends it to a room instead: the bot joins it, and the notice is no longer new.
    moved = saved(client.patch("/v1/bot-notices/erawan-ops/deploy", headers=owner, params=params,
                               json={"taken": True, "room": _room(workspace)}))
    assert moved["room"] == _room(workspace) and moved["dmOf"] is None and moved["pending"] is False
    there = saved(client.post("/v1/bot/messages", headers=bot, json={"text": "Another", "notice": "deploy"}))
    assert there["room"] == _room(workspace)
    db.expire_all()
    assert db.get(EventRecord, there["messageId"]).target == f"channel/{_room(workspace)}"

    # Left: the bot is told, and its next one is refused so it can tell someone else.
    saved(client.patch("/v1/bot-notices/erawan-ops/alert", headers=owner, params=params, json={"taken": False}))
    refused = client.post("/v1/bot/messages", headers=bot, json={"text": "Down", "notice": "alert"})
    assert refused.status_code == 409 and refused.json()["data"]["error"] == "not_taken"
    me = saved(client.get("/v1/bot/me", headers=bot))
    assert {n["key"]: n["taken"] for n in me["notices"]} == {"alert": False, "deploy": True}

    unknown = client.post("/v1/bot/messages", headers=bot, json={"text": "x", "notice": "nope"})
    assert unknown.status_code == 404 and unknown.json()["data"]["error"] == "unknown_notice"
    both = client.post("/v1/bot/messages", headers=bot, json={"text": "x", "notice": "deploy", "room": _room(workspace)})
    assert both.status_code == 400

    # Declared again: a choice stays, a notice left out is retired, a new one is new.
    saved(client.put("/v1/bot/notices", headers=bot, json={"notices": [_notice("deploy"), _notice("payment", "Paid")]}))
    bots = saved(client.get("/v1/bot-routines", headers=owner, params=params))["bots"]
    assert [(n["key"], n["pending"], n["room"]) for n in bots[0]["notices"]] == [
        ("deploy", False, _room(workspace)), ("payment", True, None)]


def test_only_whoever_paired_a_bot_or_an_admin_chooses_its_notices(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/notices", headers=bot, json={"notices": [_notice("deploy")]}))
    other = sign_in(workspace, "ben")
    params = {"network": workspace["id"]}
    assert client.patch("/v1/bot-notices/erawan-ops/deploy", headers=other, params=params,
                        json={"dm": True}).status_code == 403
    assert client.patch("/v1/bot-notices/erawan-ops/nope", headers=owner, params=params,
                        json={"dm": True}).status_code == 404
    assert client.patch("/v1/bot-notices/erawan-ops/deploy", headers=owner, params=params,
                        json={"room": "nowhere"}).status_code == 400


def test_a_notice_to_someone_who_left_goes_back_to_whoever_paired_the_bot(client, db, workspace, sign_in):
    owner = sign_in(workspace, "mia", role="admin")
    _, _, bot = _pair(client, workspace, owner)
    saved(client.put("/v1/bot/notices", headers=bot, json={"notices": [_notice("payment", "Paid")]}))
    ben = sign_in(workspace, "ben", role="admin")
    params = {"network": workspace["id"]}
    saved(client.patch("/v1/bot-notices/erawan-ops/payment", headers=ben, params=params, json={"dm": True}))
    from app.models import User, WorkspaceMembership
    gone = db.query(User).filter(User.email == "ben@issue.test").one()
    db.query(WorkspaceMembership).filter(WorkspaceMembership.user_id == gone.id).delete()
    db.commit()
    body = saved(client.post("/v1/bot/messages", headers=bot, json={"text": "฿594 hobby", "notice": "payment"}))
    assert body["dmOf"] == "mia@issue.test"
    bots = saved(client.get("/v1/bot-routines", headers=owner, params=params))["bots"]
    assert bots[0]["notices"][0]["pending"] is True and bots[0]["notices"][0]["dmOf"] == "mia@issue.test"
