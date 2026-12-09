"""Read guest request rows for the request operation and the legacy jam list."""

from sqlalchemy import select

from app.models import ThreadGuestLink, ThreadGuestRequest


def links_for(db, workspace: str, room: str | None):
    query = select(ThreadGuestLink).where(ThreadGuestLink.workspace_id == workspace)
    if room:
        query = query.where(ThreadGuestLink.channel_name == room)
    return db.execute(query.order_by(ThreadGuestLink.created_at.desc())).scalars().all()


def pending_guest_requests(db, workspace: str, room: str):
    ids = [link.id for link in links_for(db, workspace, room)]
    if not ids:
        return []
    return db.execute(select(ThreadGuestRequest).where(
        ThreadGuestRequest.link_id.in_(ids), ThreadGuestRequest.status == "pending",
    ).order_by(ThreadGuestRequest.created_at)).scalars().all()
