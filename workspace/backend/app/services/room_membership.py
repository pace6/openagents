"""Add a room participant when a person first posts there."""

from sqlalchemy import select


def join_channel_as_human(channel, payload: dict, db, metadata: dict | None = None) -> None:
    """Slack-style implicit join: the first time a human posts in a
    channel, add them to `channel_human_members` so future chat in this
    channel pushes to their devices. Idempotent — no-op when the row
    already exists. Anonymous token-only visitors leave no membership trail
    and so don't get pushed for non-mention chat.
    """
    from app.services.message_identity import human_sender_email

    email = human_sender_email(payload, metadata)
    if not email or channel is None:
        return
    from app.models import ChannelHumanMember
    existing = db.execute(
        select(ChannelHumanMember).where(
            ChannelHumanMember.channel_id == channel.id,
            ChannelHumanMember.user_email == email,
        )
    ).scalar_one_or_none()
    if existing:
        return
    db.add(ChannelHumanMember(channel_id=channel.id, user_email=email))
    db.flush()
