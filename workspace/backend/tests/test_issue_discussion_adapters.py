"""Checks of issue discussion and signal ports."""

import asyncio
import logging
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.conversations import Message
from app.business.issue_discussion import FileView, WorkRequest
from app.business.issues import IssueAuthor
from app.business.room_messages import RoomAddress, RoomChanges, RoomMessageReceipt, RoomMessageStaging
from app.business.room_post_rules import ActiveRoomWorkflow, RoomPostingIdentity
from app.business.room_routing import HumanMentionRule
from app.business.rooms import RoomLifecyclePort
from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore, PostgresIssueWorkRooms
from app.infrastructure.postgres.issues import PostgresIssueBoards, PostgresIssueSignals, PostgresIssues
from app.infrastructure.postgres.notifications import PostgresNotifications
from app.infrastructure.postgres.room_messages import PostgresRoomPosting, open_room_post_scope
from app.models import (
    ApprovalRequest, Channel, ChannelMember, EventRecord, Issue, IssueBoard, IssueComment, IssueThread,
    KanbanTask, NotificationRecord, User, WorkflowRun, Workspace, WorkspaceMember, WorkspaceMembership,
)


@pytest.fixture
def member_issue(db):
    """Seed the issue with its signed creator as its only assignee and follower."""
    workspace = Workspace(name="Issues")
    member = User(email="member@issue.test", display_name="Member")
    db.add_all([workspace, member])
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=member.id, role="member"))
    issue = Issue(id="card", workspace_id=workspace.id, number=1, title="100%_ready",
                  created_by="human:member@issue.test", assignee="human:member@issue.test")
    db.add(issue)
    db.flush()
    return issue


def test_discussion_reads_the_saved_comments_without_rooms(db, member_issue):
    """IssueDiscussionStore.discussion returns saved human and bot comments without a linked room."""
    issue = member_issue
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    db.add_all([
        IssueComment(id="labels", issue_id=issue.id, author=issue.created_by, kind="activity",
                     content="updated labels: Release", created_at=now),
        IssueComment(id="human", issue_id=issue.id, author=issue.created_by, kind="comment",
                     content="Please check the release.", created_at=now + timedelta(seconds=1)),
        IssueComment(id="bot", issue_id=issue.id, author="openagents:agent-alpha", kind="comment",
                     content="Posted by a bot.", created_at=now + timedelta(seconds=2)),
    ])
    db.commit()

    with open_read_scope(db, issue.workspace_id):
        discussion = PostgresIssueDiscussionStore().discussion(issue, [])

    comments = [(entry["id"], entry["content"]) for entry in discussion if entry["kind"] == "comment"]
    assert comments[:1] == [("human", "Please check the release.")]
    assert discussion[-1]["author"] == "openagents:agent-alpha"


def test_discussion_shows_work_room_agent_replies_as_results_in_time_then_id_order(db, member_issue):
    """IssueDiscussionStore.discussion adds a work room's agent chat as results, not thinking or team-room chat."""
    issue = member_issue
    at = datetime(2026, 2, 10, 9, tzinfo=timezone.utc)
    work = Channel(workspace_id=issue.workspace_id, name="historical-work", visibility="public")
    team = Channel(workspace_id=issue.workspace_id, name="linked-chat", visibility="public", is_channel=True)
    db.add_all([work, team, IssueComment(id="b-comment", issue_id=issue.id, author=issue.created_by,
                                         kind="comment", content="My note", created_at=at)])
    for name, kind, origin in (("a-reply", "chat", work), ("hidden", "thinking", work), ("not-work", "chat", team)):
        db.add(EventRecord(id=name, network_id=issue.workspace_id, target=f"channel/{origin.name}",
                           source="openagents:agent-alpha", type="workspace.message.posted",
                           timestamp=int(at.timestamp() * 1000), payload={"content": name, "message_type": kind}))
    db.commit()

    with open_read_scope(db, issue.workspace_id):
        discussion = PostgresIssueDiscussionStore().discussion(issue, [work, team])

    assert [(entry["id"], entry["kind"]) for entry in discussion] == [("a-reply", "result"), ("b-comment", "comment")]
    assert discussion[0]["reply_channel_name"] == "historical-work"


def test_approval_discussion_selects_issue_requests_in_the_named_rooms(db, member_issue):
    """Approvals.discussion returns this Workspace's issue agent requests held in the linked rooms."""
    here = member_issue.workspace_id
    other = Workspace(name="Other")
    db.add(other)
    db.flush()
    for key, workspace, room, kind in (("held", here, "work", "issue_agent_request"),
                                       ("elsewhere", here, "general", "issue_agent_request"),
                                       ("other-kind", here, "work", "agent_action"),
                                       ("foreign", other.id, "work", "issue_agent_request")):
        db.add(ApprovalRequest(id=key, workspace_id=workspace, channel_name=room, requested_by="agent-alpha",
                               kind=kind, action="Review"))
    db.commit()

    with open_read_scope(db, here):
        assert [row.id for row in PostgresApprovals().discussion(here, ["work"])] == ["held"]


def test_issue_save_round_trips_then_clears_a_calendar_date(db, engine,member_issue):
    """Issues.save persists a calendar date and clears it on a later save."""
    issue_id, workspace_id = member_issue.id, member_issue.workspace_id
    db.commit()
    db.expunge(member_issue)
    for due in (date(2028, 2, 29), None):
        member_issue.due_date = due
        with open_read_scope(db, workspace_id):
            PostgresIssues().save(member_issue)
            db.commit()
        with Session(engine) as other:
            assert other.get(Issue, issue_id).due_date == due
        db.expunge(member_issue)


def test_issue_assignment_signal_skips_the_acting_member(db, member_issue):
    """IssueSignals.assigned suppresses a notification when the assignee is the actor."""
    issue = member_issue
    author = IssueAuthor(issue.created_by, "Member")
    with open_read_scope(db, issue.workspace_id):
        PostgresIssueSignals().assigned(issue, author)
        db.commit()

    assert db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []


def test_issue_work_event_access_reads_the_workspace_after_an_earlier_commit(db, engine):
    """IssueWorkRooms.event_write_allowed rereads a Workspace deleted during work dispatch."""
    workspace = Workspace(name="Issue work", require_login=True, password_hash="issue-work-credential")
    db.add(workspace)
    db.flush()
    workspace_id = workspace.id
    db.commit()
    rooms = PostgresIssueWorkRooms(Mock(spec=RoomLifecyclePort), Mock(spec=RoomMessageStaging), nullcontext, None)

    with open_read_scope(db, workspace_id):
        assert rooms.event_write_allowed()
        db.commit()
        with Session(engine) as writer:
            writer.get(Workspace, workspace_id).status = "deleted"
            writer.commit()
        assert not rooms.event_write_allowed()


def test_save_persists_an_issue_roster_tombstone(db, engine,member_issue):
    """Issues.save persists the removed entry for a previously inferred agent."""
    issue = member_issue
    issue_id = issue.id
    db.commit()
    removed = [{"source": "openagents:agent-alpha", "name": "agent-alpha", "removed": True}]
    with open_read_scope(db, issue.workspace_id):
        issue.participants = removed
        PostgresIssues().save(issue)
        db.commit()

    with Session(engine) as reader:
        assert reader.get(Issue, issue_id).participants == removed


def test_delete_removes_the_board_row_on_commit(db, engine,member_issue):
    """Boards.delete removes the board after its issues have moved to Team."""
    workspace_id = member_issue.workspace_id
    board = IssueBoard(id="shipping", workspace_id=workspace_id, name="Shipping",
                       created_by=member_issue.created_by)
    db.add(board)
    db.commit()

    with open_read_scope(db, workspace_id):
        PostgresIssueBoards().delete(board)
        db.commit()

    with Session(engine) as reader:
        assert reader.get(IssueBoard, "shipping") is None


def test_issue_delete_clears_comments_and_room_links_but_keeps_the_task(db, engine, member_issue, caplog):
    """Issues.delete writes the audit line and applies the issue foreign keys when the caller commits."""
    workspace_id, issue_id = member_issue.workspace_id, member_issue.id
    room = Channel(workspace_id=workspace_id, name="issue-work-existing", status="active")
    db.add(room)
    db.flush()
    note = IssueComment(issue_id=issue_id, author="human:alice", content="A comment")
    db.add_all([
        note,
        IssueThread(issue_id=issue_id, channel_id=room.id),
        KanbanTask(id="card", issue_id=issue_id, workspace_id=workspace_id,
                   title="Card", created_by="human:alice"),
    ])
    db.flush()
    note_id, room_id = note.id, room.id
    db.commit()

    with open_read_scope(db, workspace_id), caplog.at_level(logging.INFO, logger="app.routers.issues"):
        PostgresIssues().delete(member_issue, [room], "alice@issue.test")
        db.commit()

    assert [record.getMessage() for record in caplog.records if record.name == "app.routers.issues"] == [
        f"issue deleted ws={workspace_id} id=card title='100%_ready' by=alice@issue.test retired=['issue-work-existing']"]
    with Session(engine) as reader:
        assert reader.get(Issue, issue_id) is None
        assert reader.get(IssueComment, note_id) is None
        assert reader.get(IssueThread, (issue_id, room_id)) is None
        assert reader.get(KanbanTask, "card").issue_id is None


def test_dismiss_issue_clears_its_signal_and_its_completion_notice(db, engine,member_issue):
    """NotificationWrites.dismiss_issue dismisses both notice sources for the retired card."""
    workspace, issue_id = member_issue.workspace_id, member_issue.id
    for key, channel, kind, ref in [
        ("signal", f"issue:{issue_id}", "issue", None),
        ("done", "issue-work-existing", "issue_completed", f"event:{issue_id}"),
    ]:
        db.add(NotificationRecord(
            id=key, workspace_id=workspace, channel_name=channel, kind=kind, action_ref=ref,
            title="t", message="m", recipient_email="reviewer@issue.test", created_by="human:alice",
        ))
    db.commit()

    with open_read_scope(db, workspace):
        PostgresNotifications().dismiss_issue(workspace, issue_id, ["issue-work-existing"])
        db.commit()

    with Session(engine) as reader:
        assert reader.get(NotificationRecord, "signal").status == "dismissed"
        assert reader.get(NotificationRecord, "done").status == "dismissed"


def test_link_room_does_not_insert_a_second_link(db, engine,member_issue):
    """Issues.link_room accepts an existing link without inserting it again."""
    workspace, issue_id = member_issue.workspace_id, member_issue.id
    channel = Channel(workspace_id=workspace, name="general", status="active", is_channel=True)
    db.add(channel)
    db.flush()
    channel_id = channel.id
    with open_read_scope(db, workspace):
        issues = PostgresIssues()
        issues.link_room(member_issue, channel_id)
        db.flush()
        issues.link_room(member_issue, channel_id)
        db.commit()
    with Session(engine) as reader:
        (link,) = reader.scalars(select(IssueThread)).all()
        assert (link.issue_id, link.channel_id) == (issue_id, channel_id)


def test_issue_stage_post_uses_leading_mentions_and_preserves_the_room_text(db, member_issue):
    """IssueWorkRooms.stage_post submits the continuation's original room, author and text."""
    source = "human:reviewer@issue.test"
    room_name = "issue-work-existing"
    content = "@agent-beta @agent-alpha please review"
    request = WorkRequest("", IssueAuthor(source, "Reviewer"), ("agent-alpha", "agent-beta"), content)

    class RecordingPosts:
        async def stage_message(self, message, *, mention_rule):
            assert mention_rule is HumanMentionRule.LEADING_FIRST
            return RoomMessageReceipt(message)

    rooms = PostgresIssueWorkRooms(Mock(spec=RoomLifecyclePort), RecordingPosts(), open_room_post_scope, None)
    with open_read_scope(db, member_issue.workspace_id):
        post = rooms.stage_post(room_name, request, content, [])

    assert (post.source, post.target, post.payload["content"]) == (source, f"channel/{room_name}", content)


def test_stage_does_not_join_an_unselected_agent_to_issue_rooms(db, engine,member_issue):
    """RoomPosting.stage persists only the selected joins for an Issue continuation."""
    workspace_id = member_issue.workspace_id
    names = ("issue-work-old", "issue-work-recent")
    rooms = [Channel(workspace_id=workspace_id, name=name, status="active", visibility="public")
             for name in names]
    db.add_all(rooms)
    db.flush()
    db.add_all(ChannelMember(channel_id=room.id, agent_name="agent-alpha") for room in rooms)
    db.commit()
    post = Message("issue-post", workspace_id, "workspace.message.posted", "human:reviewer@issue.test",
                   f"channel/{names[1]}", 100, {"content": '@agent-alpha follow up on "@agent-beta"'},
                   {"target_agents": ["agent-alpha"]}, "network")

    with open_room_post_scope(db, workspace_id):
        PostgresRoomPosting(Mock(), Mock(), Mock()).stage(post, RoomChanges(agents_to_join=("agent-alpha",)))
        db.commit()

    with Session(engine) as reader:
        members = reader.execute(select(Channel.name, ChannelMember.agent_name)
                                 .join(ChannelMember, ChannelMember.channel_id == Channel.id)
                                 .where(Channel.workspace_id == workspace_id)
                                 .order_by(Channel.name, ChannelMember.agent_name)).all()
    assert members == [(name, "agent-alpha") for name in sorted(names)]


def test_issue_stage_post_passes_the_selected_file_to_the_room(db, engine,member_issue):
    """IssueWorkRooms.stage_post sends the attachment in the room message payload."""
    sent = []

    class RecordingPosts:
        async def stage_message(self, message, *, mention_rule):
            sent.append(message)
            return RoomMessageReceipt(message)

    request = WorkRequest("Review evidence", IssueAuthor("human:alice", "Alice"), ("agent-alpha",),
                          "@agent-alpha see the clip")
    clip = FileView("clip", "bug.mp4", "video/mp4", 9)
    rooms = PostgresIssueWorkRooms(Mock(spec=RoomLifecyclePort), RecordingPosts(), open_room_post_scope, None)
    with open_read_scope(db, member_issue.workspace_id):
        rooms.stage_post("issue-work-existing", request, request.instruction, [clip])

    (post,) = sent
    assert post.payload["attachments"] == [
        {"file_id": "clip", "filename": "bug.mp4", "content_type": "video/mp4", "size": 9},
    ]


@pytest.mark.parametrize("mode, targets", [
    pytest.param("proactive", ["agent-beta"], id="proactive"),
    pytest.param("passive", [], id="passive"),
])
def test_room_conversation_targets_keep_issue_reply_mode(db, member_issue, mode, targets):
    """RoomRoutingFacts.conversation_targets reserves fallback for the proactive reply."""
    workspace_id = member_issue.workspace_id
    room = Channel(workspace_id=workspace_id, name="issue-work-existing", status="active", visibility="public",
                   response_mode=mode)
    db.add(room)
    db.flush()
    db.add_all([WorkspaceMember(workspace_id=workspace_id, agent_name="agent-beta", status="online"),
                ChannelMember(channel_id=room.id, agent_name="agent-beta")])
    db.commit()
    actor = "reviewer@issue.test"
    post = Message("reply", workspace_id, "workspace.message.posted", f"human:{actor}",
                   RoomAddress(f"channel/{room.name}"), 100, {"content": "Please ask @agent-beta+ops"}, {}, "network")
    posting = PostgresRoomPosting(Mock(), Mock(), Mock())
    identity = RoomPostingIdentity(actor, "Reviewer", False, True, False, False)

    with open_room_post_scope(db, workspace_id):
        destination = posting.room(post)
        actual = asyncio.run(posting.conversation_targets(
            post, destination, ["agent-beta"], identity, [], blocked_agents=(),
            mention_rule=HumanMentionRule.LEADING_FIRST,
        ))

    assert actual == targets


def test_room_reads_the_active_workflow_steps_assignee(db, member_issue):
    """RoomRoutingFacts.workflow reads a running human step without selecting an agent."""
    workspace_id = member_issue.workspace_id
    room = Channel(workspace_id=workspace_id, name="issue-workflow", status="active", visibility="public",
                   orchestration_mode="workflow", workflow_id="issue-template")
    db.add(room)
    assignee = {"kind": "human", "human": "reviewer@issue.test"}
    db.add(WorkflowRun(workspace_id=workspace_id, channel_name=room.name, workflow_id=room.workflow_id,
                       snapshot={"steps": [{"id": "work", "assignee": assignee}]}, current_step="work", status="running"))
    db.commit()
    post = Message("reply", workspace_id, "workspace.message.posted", "human:reviewer@issue.test",
                   RoomAddress(f"channel/{room.name}"), 100, {"content": "@agent-alpha please review"}, {}, "network")
    posting = PostgresRoomPosting(Mock(), Mock(), Mock())

    with open_room_post_scope(db, workspace_id):
        workflow = posting.workflow(posting.room(post))

    assert workflow == ActiveRoomWorkflow(None)


def test_append_persists_issue_room_target_order_and_body(db, engine,member_issue):
    """Messages.append saves the ordered Issue reply targets and the original body."""
    workspace_id = member_issue.workspace_id
    room = Channel(workspace_id=workspace_id, name="issue-work-existing", status="active", visibility="public")
    db.add(room)
    db.commit()
    content = "@agent-beta @agent-alpha please review"
    targets = ["agent-beta", "agent-alpha"]
    post = Message("reply", workspace_id, "workspace.message.posted", "human:reviewer@issue.test",
                   f"channel/{room.name}", 100, {"content": content, "message_type": "chat"},
                   {"target_agents": targets}, "network")
    work = PostgresUnitOfWork(None)

    with open_read_scope(db, workspace_id):
        work.open()
        PostgresMessages(work).append(post)
        work.commit()

    with Session(engine) as reader:
        saved = reader.get(EventRecord, post.id)
        assert (saved.source, saved.target, saved.payload["content"], saved.metadata_["target_agents"]) == (
            post.source, post.target, content, targets,
        )
