"""Storage for issue comments and the caller's in-app notification transaction."""

import re
from datetime import datetime, timezone
from functools import partial

from sqlalchemy import select

from app.business.issue_discussion import issue_followers
from app.business.notifications import NotificationDraft
from app.business.post_audience import mentioned_emails, readable_mentions, snippet
from app.models import IssueComment, NotificationRecord


def append_issue_comment(
    db, issue, author, content, kind="comment", source_event_id=None, author_name=None
):
    comment = IssueComment(
        issue_id=issue.id,
        author=author,
        author_name=author_name,
        content=content,
        kind=kind,
        source_event_id=source_event_id,
    )
    db.add(comment)
    issue.updated_at = datetime.now(timezone.utc)
    return comment


def issue_signal_channel(issue_id) -> str:
    """Signal channel for an issue; the web app reads it as `issue:<id>`."""
    return f"issue:{issue_id}"


def signal_issue_people(db, workspace, issue, actor, emails, kind, title, message):
    """File personal unread signals about an issue; never to the actor."""
    from app.infrastructure.postgres.notifications import stage_notification_in_session
    from app.infrastructure.postgres.post_audience import is_member

    me = actor.removeprefix("human:").lower()
    sent = set()
    for email in sorted({e.lower() for e in emails if e and "@" in e} - {me}):
        if not is_member(db, workspace, email):
            continue
        sent.add(email)
        # Activity collapses into the person's one unread row for the issue;
        # mentions stay individual so each can be found.
        latest = db.execute(select(NotificationRecord).where(
            NotificationRecord.workspace_id == str(workspace.id),
            NotificationRecord.recipient_email == email,
            NotificationRecord.channel_name == issue_signal_channel(issue.id),
            NotificationRecord.kind == "issue",
            NotificationRecord.is_read.is_(False),
            NotificationRecord.status == "active",
        ).limit(1)).scalar_one_or_none() if kind == "issue" else None
        if latest is not None:
            latest.title, latest.message, latest.created_by = title, message, actor
            latest.created_at = datetime.now(timezone.utc)
            continue
        stage_notification_in_session(db, str(workspace.id), NotificationDraft(
            source=actor,
            kind=kind,
            recipient_email=email,
            channel_name=issue_signal_channel(issue.id),
            title=title,
            message=message,
            reason="mention",
            # Phones open `channel` as a thread; an issue id would not resolve.
            push=False,
        ))
    return sent


def issue_snippet(content):
    return snippet(content)


def notify_issue_activity(db, workspace, issue, actor, actor_name, content, activity=None):
    """Signal people @mentioned in `content`; with `activity`, also the issue's followers."""
    from app.infrastructure.postgres.post_audience import display_name, person_keys

    workspace_id = str(workspace.id)
    name = actor_name or actor.split(":", 1)[-1]
    prose = re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?m:^>.*$)", "", content or "")
    message = snippet(readable_mentions(prose, partial(display_name, db, workspace_id)))
    named = mentioned_emails({"content": prose}, partial(person_keys, db, workspace_id))
    mentioned = signal_issue_people(
        db, workspace, issue, actor, named,
        "mention", f"{name} mentioned you in {issue.title}", message)
    if activity:
        signal_issue_people(db, workspace, issue, actor, issue_followers(issue) - mentioned,
                       "issue", f"{name} {activity} {issue.title}", message)
