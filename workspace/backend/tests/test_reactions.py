import pytest
from sqlalchemy import select
from app.models import EventRecord, MessageReaction
from app.routers import reactions
from tests.test_visibility import people, no_push, _bearer, _create_thread


def test_reactions_are_personal_idempotent_and_do_not_dispatch(client,workspace,people,db):
    _create_thread(client,workspace,name='react',by='mia',visibility='public')
    db.add(EventRecord(id='human-msg',network_id=workspace['id'],type='workspace.message.posted',source='human:mia@acme.test',target='channel/react',payload={'content':'Hello'},timestamp=1))
    db.commit()
    url=f"/v1/reactions/human-msg?network={workspace['id']}"
    for _ in range(2):
        response=client.put(url,headers=_bearer('mia'),json={'emoji':'👍','active':True})
        assert response.status_code==200,response.text
        assert response.json()['data']==[{'emoji':'👍','count':1,'mine':True,'people':['mia@acme.test']}]
    response=client.put(url,headers=_bearer('adam'),json={'emoji':'👍','active':True})
    # Who gave it, in the order they did.
    assert response.json()['data']==[{'emoji':'👍','count':2,'mine':True,'people':['mia@acme.test','adam@acme.test']}]
    response=client.put(url,headers=_bearer('mia'),json={'emoji':'👍','active':False})
    assert response.json()['data']==[{'emoji':'👍','count':1,'mine':False,'people':['adam@acme.test']}]
    assert len(db.execute(select(MessageReaction)).scalars().all())==1
    assert len(db.execute(select(EventRecord).where(EventRecord.type=='workspace.message.posted')).scalars().all())==1
    assert client.put(url,headers=_bearer('adam'),json={'emoji':'bad','active':True}).status_code==422


def test_reactions_respect_private_threads_and_dms(client,workspace,people,db):
    _create_thread(client,workspace,name='secret-react',by='mia')
    for mid,source,target in [('private','human:mia@acme.test','channel/secret-react'),('dm','human:mia@acme.test','human:vic@acme.test'),('agent','openagents:agent-alpha','channel/secret-react')]:
        db.add(EventRecord(id=mid,network_id=workspace['id'],type='workspace.message.posted',source=source,target=target,payload={'content':'secret'},timestamp=1))
    db.commit()
    for mid in ['private','dm','agent']:
        assert client.put(f"/v1/reactions/{mid}?network={workspace['id']}",headers=_bearer('adam'),json={'emoji':'❤️','active':True}).status_code==404
    result=client.post(f"/v1/reactions/query?network={workspace['id']}",headers=_bearer('adam'),json={'ids':['private','dm','agent']})
    assert result.json()['data']=={}
    assert client.put(f"/v1/reactions/dm?network={workspace['id']}",headers=_bearer('mia'),json={'emoji':'❤️','active':True}).status_code==200


def test_catalogue_and_reactions_accept_single_unicode_sequences(client, workspace, people, db):
    catalogue = client.get("/v1/reactions/catalog").json()["data"]
    assert any(
        entry == {"emoji": "🐈", "name": "cat"}
        for group in catalogue for entry in group["emojis"]
    )
    _create_thread(client, workspace, name="emoji", by="mia", visibility="public")
    db.add(EventRecord(id="more-emoji", network_id=workspace["id"], type="workspace.message.posted",
                       source="human:mia@acme.test", target="channel/emoji", payload={"content": "Hello"}, timestamp=1))
    db.commit()
    url = f"/v1/reactions/more-emoji?network={workspace['id']}"
    for emoji in ["🚀", "🐈", "🇹🇭", "👩🏽‍💻", "1️⃣", "❤", "❤️"]:
        assert client.put(url, headers=_bearer("mia"), json={"emoji": emoji, "active": True}).status_code == 200
    for value in ["cat", "🐈😺", " 🐈", "1", ":cat:"]:
        assert client.put(url, headers=_bearer("mia"), json={"emoji": value, "active": True}).status_code == 422
    listed = client.post(f"/v1/reactions/query?network={workspace['id']}", headers=_bearer("mia"),
                         json={"ids": ["more-emoji"]}).json()["data"]["more-emoji"]
    assert {reaction["emoji"] for reaction in listed} == {"🚀", "🐈", "🇹🇭", "👩🏽‍💻", "1️⃣", "❤️"}


def test_quick_reactions_are_validated_and_private_to_each_person(client, workspace, people):
    url = "/v1/personal-settings/quick_reactions"
    network = workspace["id"]
    choices = ["🐈", "🚀", "👩🏽‍💻", "❤", "👍", "😢"]
    assert client.put(url, headers=_bearer("mia"), json={"network": network, "value": choices}).status_code == 200
    for invalid in [choices[:-1], ["plain text", *choices[1:]], [*choices[:4], "❤️", "😢"]]:
        assert client.put(url, headers=_bearer("mia"), json={"network": network, "value": invalid}).status_code == 400
    assert client.get(url, params={"network": network}, headers=_bearer("mia")).json()["data"]["value"] == [
        "🐈", "🚀", "👩🏽‍💻", "❤️", "👍", "😢",
    ]
    assert client.get(url, params={"network": network}, headers=_bearer("adam")).json()["data"]["value"] is None


def test_query_checks_each_room_once_per_request(client, workspace, people, db, monkeypatch):
    _create_thread(client, workspace, name="visible-room", by="mia", visibility="public")
    _create_thread(client, workspace, name="hidden-room", by="mia")
    rooms = {"visible-room": 20, "hidden-room": 2}
    ids = []
    for room, count in rooms.items():
        for index in range(count):
            msg_id = f"{room}-{index}"
            ids.append(msg_id)
            db.add(EventRecord(id=msg_id, network_id=workspace["id"], type="workspace.message.posted",
                               source="human:mia@acme.test", target=f"channel/{room}",
                               payload={"content": "Hello"}, timestamp=index))
    db.commit()

    checked = []
    original = reactions.can_view_channel

    def record_check(db, workspace_id, viewer, channel):
        checked.append(channel.name)
        return original(db, workspace_id, viewer, channel)

    monkeypatch.setattr(reactions, "can_view_channel", record_check)
    result = client.post(f"/v1/reactions/query?network={workspace['id']}",
                         headers=_bearer("adam"), json={"ids": ids})
    assert result.status_code == 200, result.text
    assert set(result.json()["data"]) == set(ids[:20])
    assert sorted(checked) == sorted(rooms)


def test_people_react_to_a_bots_answer_but_not_its_status(client,workspace,people,db):
    _create_thread(client,workspace,name='bot-react',by='mia',visibility='public')
    db.add(EventRecord(id='bot-answer',network_id=workspace['id'],type='workspace.message.posted',source='openagents:agent-alpha',target='channel/bot-react',payload={'content':'Done'},timestamp=1))
    db.add(EventRecord(id='bot-status',network_id=workspace['id'],type='workspace.message.posted',source='openagents:agent-alpha',target='channel/bot-react',payload={'content':'working','message_type':'status'},timestamp=2))
    db.commit()
    response=client.put(f"/v1/reactions/bot-answer?network={workspace['id']}",headers=_bearer('mia'),json={'emoji':'✅','active':True})
    assert response.status_code==200,response.text
    assert response.json()['data']==[{'emoji':'✅','count':1,'mine':True,'people':['mia@acme.test']}]
    assert client.put(f"/v1/reactions/bot-status?network={workspace['id']}",headers=_bearer('mia'),json={'emoji':'✅','active':True}).status_code==404
    # A reaction is no message: nothing new for an agent to pick up.
    assert len(db.execute(select(EventRecord).where(EventRecord.type=='workspace.message.posted')).scalars().all())==2


# -- A reaction on a bot's message wakes that bot (Pixel Team #21) -----------

def _bot_answer(db, workspace, room="react", bot="nok", text="ยอดขายเดือนนี้ 1.2 ล้าน"):
    from app.models import CloudAgentConfig, WorkspaceMember
    if db.get(WorkspaceMember, (workspace["id"], bot)) is None:
        db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name=bot, owner_email="adam@acme.test", status="online"))
        db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name=bot, provider="hermes", model="hermes",
                                api_key="k", base_url="https://hermes.test", status="active"))
    db.add(EventRecord(id="bot-msg", network_id=workspace["id"], type="workspace.message.posted",
                       source=f"openagents:{bot}", target=f"channel/{room}",
                       payload={"content": text, "message_type": "chat"}, timestamp=1))
    db.commit()


def _woken(monkeypatch, allowed=True):
    from unittest.mock import Mock

    from app.services import access_model, bot_reactions, cloud_agent
    wakes = Mock()
    monkeypatch.setattr(cloud_agent._cloud_executor, "submit", wakes)
    monkeypatch.setattr(bot_reactions, "_first_wake", lambda *a: True)
    monkeypatch.setattr(access_model, "can_use_agent", lambda *a: allowed)
    return wakes


@pytest.mark.parametrize("emoji", ["👀", "🐈"])
def test_a_reaction_on_a_bots_answer_wakes_that_bot_as_feedback(client, workspace, people, db, monkeypatch, emoji):
    _create_thread(client, workspace, name="react", by="mia", visibility="public")
    _bot_answer(db, workspace)
    wakes = _woken(monkeypatch)
    r = client.put(f"/v1/reactions/bot-msg?network={workspace['id']}", headers=_bearer("mia"), json={"emoji": emoji, "active": True})
    assert r.status_code == 200, r.text
    wakes.assert_called_once()
    trigger = wakes.call_args.args[2]
    assert trigger["source"] == "human:mia@acme.test" and trigger["target"] == "channel/react"
    assert trigger["metadata"]["target_agents"] == ["nok"]
    assert trigger["metadata"]["reaction"] == {"message_id": "bot-msg", "emoji": emoji, "by": "mia@acme.test",
                                               "text": trigger["payload"]["content"]}
    said = trigger["payload"]["content"]
    assert f"reacted {emoji}" in said and "ยอดขายเดือนนี้ 1.2 ล้าน" in said and "NO_REPLY" in said
    # Taking it away wakes nobody.
    client.put(f"/v1/reactions/bot-msg?network={workspace['id']}", headers=_bearer("mia"), json={"emoji": emoji, "active": False})
    assert wakes.call_count == 1


def test_a_reaction_by_somebody_who_may_not_call_the_bot_wakes_nobody(client, workspace, people, db, monkeypatch):
    _create_thread(client, workspace, name="react", by="mia", visibility="public")
    _bot_answer(db, workspace)
    wakes = _woken(monkeypatch, allowed=False)
    client.put(f"/v1/reactions/bot-msg?network={workspace['id']}", headers=_bearer("mia"), json={"emoji": "👍", "active": True})
    wakes.assert_not_called()


def test_the_same_reaction_wakes_once_a_minute():
    from app.services import bot_reactions

    class Redis:
        def __init__(self):
            self.keys = set()

        def set(self, key, value, nx=False, ex=None):
            if key in self.keys:
                return None
            self.keys.add(key)
            return True

    from app import cache
    redis = Redis()
    original = cache._lazy_client
    cache._lazy_client = lambda: redis
    try:
        assert bot_reactions._first_wake("m", "a@x", "👍") is True
        assert bot_reactions._first_wake("m", "a@x", "👍") is False
        assert bot_reactions._first_wake("m", "a@x", "🎉") is True
    finally:
        cache._lazy_client = original


def _run_on_reaction(client, workspace, people, db, monkeypatch, answer):
    import asyncio
    from types import SimpleNamespace

    from app.services import bot_reactions, hermes_agent
    _create_thread(client, workspace, name="react", by="mia", visibility="public")
    _bot_answer(db, workspace)
    monkeypatch.setattr(bot_reactions, "_first_wake", lambda *a: True)
    from app.services import access_model
    monkeypatch.setattr(access_model, "can_use_agent", lambda *a: True)
    agent, trigger = bot_reactions.trigger_for(db, workspace["id"], db.get(EventRecord, "bot-msg"), "mia@acme.test", "👍")
    told = []

    async def fake_run(target, text, session_key, event_id, notes):
        told.append(text)
        return answer

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    target = hermes_agent.RunTarget(root="https://hermes.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], trigger, SimpleNamespace(agent_name=agent), 0, target))
    db.expire_all()
    posted = db.execute(select(EventRecord).where(EventRecord.source == "openagents:nok", EventRecord.id != "bot-msg")).scalars().all()
    return told, posted


def test_a_bot_that_only_takes_note_of_a_reaction_posts_nothing(client, workspace, people, db, monkeypatch):
    told, posted = _run_on_reaction(client, workspace, people, db, monkeypatch, "NO_REPLY")
    assert "reacted 👍" in told[0]
    assert posted == []


def test_a_bot_that_answers_a_reaction_answers_under_its_message(client, workspace, people, db, monkeypatch):
    told, posted = _run_on_reaction(client, workspace, people, db, monkeypatch, "ขอบคุณครับ ตัวเลขนี้รวมภาษีแล้ว")
    (reply,) = posted
    assert reply.payload["content"].startswith("ขอบคุณครับ")
    assert (reply.metadata_ or {}).get("in_reply_to") == "bot-msg"
