"""Storage and projection helpers for existing issue discussions and room links."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.models import Channel, IssueComment, IssueThread
from app.services.event_store import (
    Channels, ChatKind, EventMatch, EventStore, EventTargetIds, Latest, Order,
    Service, StartsWith, UnsharedIssueReply, Whole,
)


def issue_time(value):
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def comment_data(comment):
    return {
        key: getattr(comment, key)
        for key in ("id", "author", "author_name", "content", "kind", "source_event_id")
    } | {
        "file_ids": comment.file_ids or [],
        "created_at": issue_time(comment.created_at),
    }


def link_issue_room(db, issue, channel):
    if db.get(IssueThread, (issue.id, channel.id)) is None:
        db.add(IssueThread(issue_id=issue.id, channel_id=channel.id))
    issue.updated_at = datetime.now(timezone.utc)


def linked_issue_rooms(db, issue):
    return list(
        db.execute(
            select(Channel)
            .join(IssueThread, IssueThread.channel_id == Channel.id)
            .where(
                IssueThread.issue_id == issue.id,
                Channel.workspace_id == issue.workspace_id,
                Channel.status != "deleted",
            )
            .order_by(IssueThread.created_at)
        ).scalars()
    )


def issue_participants(db, issue, channels):
    people = {issue.created_by: {"source": issue.created_by, "name": issue.created_by_name or issue.created_by.split(":", 1)[-1]}}
    for comment in db.execute(select(IssueComment).where(IssueComment.issue_id == issue.id)).scalars():
        people[comment.author] = {"source": comment.author, "name": comment.author_name or comment.author.split(":", 1)[-1]}
    for channel in channels:
        for agent in channel.participants:
            people[f"openagents:{agent.agent_name}"] = {"source": f"openagents:{agent.agent_name}", "name": agent.agent_name}
    for person in issue.participants or []:
        if person.get("removed"):
            people.pop(person["source"], None)
        else:
            people[person["source"]] = person
    return list(people.values())


def discussion_entries(db, issue, channels, limit=None):
    """Merge saved comments and projected replies for display and handoff."""
    query = select(IssueComment).where(IssueComment.issue_id == issue.id)
    if limit:
        query = query.where(IssueComment.kind.in_(["comment", "result"]))
    query = query.order_by(IssueComment.created_at.desc(), IssueComment.id.desc())
    comments = db.scalars(query.limit(limit) if limit else query).all()
    discussion = [comment_data(comment) for comment in comments]
    # A channel is a team's chat room, not a thread working on this issue: its
    # agent replies are about anything, so they stay out of the issue (#56).
    names = [f"channel/{channel.name}" for channel in channels if not channel.is_channel]
    if names:
        store = EventStore(db, issue.workspace_id, Service())
        window = Latest(limit) if limit else Whole(Order.NEWEST)
        replies = store.read_messages(
            Channels(tuple(name.removeprefix("channel/") for name in names)), window,
            EventMatch(source=StartsWith("openagents:"), chat=ChatKind.INCLUDING_MISSING,
                       nonblank=True, relation=UnsharedIssueReply(issue.id)),
        )
        for reply in replies:
            discussion.append({"id": reply.id, "source_event_id": reply.id,
                "author": reply.source, "author_name": reply.source.split(":", 1)[-1],
                "content": (reply.payload or {}).get("content", ""), "kind": "result",
                "created_at": datetime.fromtimestamp(reply.timestamp / 1000, timezone.utc).isoformat()})
    discussion.sort(key=lambda item: (item["created_at"], item["id"]))
    replyable = {f"channel/{c.name}": c.name for c in channels if c.status == "active" and not c.service_id}
    source_ids = [item["source_event_id"] for item in discussion if item.get("source_event_id")]
    if replyable and source_ids:
        rooms = Channels(tuple(replyable.values()))
        origins = EventStore(db, issue.workspace_id, Service()).get_events(EventTargetIds(tuple(source_ids), rooms))
        for item in discussion:
            item["reply_channel_name"] = replyable.get(origins.get(item.get("source_event_id")))
    return discussion[-limit:] if limit else discussion
