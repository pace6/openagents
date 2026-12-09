"""Watch, Routine and Timer behavior at v79, through their production entries."""

from sqlalchemy.orm import Session

from app.models import AgentWatch
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.scheduler_helpers import committed_messages, delivery, new_watch, room  # noqa: F401


def test_sharing_persists_the_persons_kickoff_without_waking_the_watch(
    client, db, workspace, sign_in, delivery,
):
    """Cross-module smoke for the Sharing kickoff and WatchFollowUp.wake_watchers; waits for Sharing.

    The kickoff has a human source, so it never becomes a watch reply candidate.
    """
    who = sign_in(workspace, "requester")
    room(db, workspace, "origin")
    watch = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha"))["watch"]
    request = saved(client.post("/v1/agents/agent-alpha/requests", headers=who,
                                json={"network": workspace["id"], "content": "Inspect the queue"}))
    kickoff = [row for row in committed_messages(db, workspace, "human:Requester")
               if row.target == f"channel/{request['channel']}"]
    assert len(kickoff) == 1
    assert [entry["id"] for entry in delivery.invocations] == [kickoff[0].id]
    with Session(db.get_bind()) as reader:
        assert reader.get(AgentWatch, watch["id"]).fires == 0
    assert committed_messages(db, workspace, "system:watch") == []
