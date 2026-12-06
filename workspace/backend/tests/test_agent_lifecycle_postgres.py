from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm import Session

from app.models import Channel, EventRecord, Workspace, WorkspaceMember
from app.routers.network import JoinRequest, RemoveRequest, join_network, remove_agent


def test_legacy_master_removal_with_multiple_successors_raises_and_rolls_back(postgres_scratch):
    engine, _ = postgres_scratch
    network = str(uuid4())
    token = f"test-{network}"
    with Session(engine) as db:
        db.add(Workspace(id=network, name="Master removal", password_hash=token))
        db.flush()
        db.add_all([
            WorkspaceMember(workspace_id=network, agent_name="old", role="master"),
            WorkspaceMember(workspace_id=network, agent_name="next-a", role="member"),
            WorkspaceMember(workspace_id=network, agent_name="next-b", role="member"),
            Channel(workspace_id=network, name="team", master_agent="old"),
        ])
        db.commit()

    with pytest.raises(MultipleResultsFound), Session(engine) as db:
        remove_agent(RemoveRequest(network=network, agent_name="old"), db=db,
                     x_workspace_token=token, authorization=None)

    with Session(engine) as db:
        old = db.get(WorkspaceMember, (network, "old"))
        assert (old.role, old.status) == ("master", "offline")
        assert db.scalar(select(Channel.master_agent).where(Channel.workspace_id == network)) == "old"
        assert db.scalar(select(EventRecord.id).where(EventRecord.network_id == network)) is None


def test_same_name_concurrent_joins_save_both_receipts_and_rotate_the_session(postgres_scratch):
    engine, _ = postgres_scratch
    network = str(uuid4())
    token = f"test-{network}"
    with Session(engine) as db:
        db.add(Workspace(id=network, name="Concurrent joins", password_hash=token))
        db.commit()
    start = Barrier(2, timeout=5)

    def join():
        with Session(engine) as db:
            start.wait()
            return join_network(JoinRequest(network=network, agent_name="same-name", token=token), db=db)

    with ThreadPoolExecutor(max_workers=2) as callers:
        first, second = (callers.submit(join) for _ in range(2))
        replies = [first.result(timeout=10), second.result(timeout=10)]
    assert [reply["code"] for reply in replies] == [0, 0]
    sessions = {reply["data"]["session_id"] for reply in replies}
    assert len(sessions) == 2
    with Session(engine) as db:
        member = db.get(WorkspaceMember, (network, "same-name"))
        assert member.status == "online" and member.session_id in sessions
        receipts = db.scalars(select(EventRecord).where(
            EventRecord.network_id == network, EventRecord.type == "network.agent.join",
        )).all()
        assert len(receipts) == 2
        assert {row.metadata_["session_id"] for row in receipts} == sessions
