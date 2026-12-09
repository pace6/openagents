"""Entries of guest posting (business/guest_posting.py) for the guest-link routes."""

import asyncio
from contextlib import AbstractContextManager
from typing import Callable

from app.business.guest_posting import GuestPost, GuestPosting, LinkOwnerRoom, NotDelivered, SavedReceipt

_operations: GuestPosting
_open_scope: Callable[..., AbstractContextManager]
_open_post_scope: Callable[..., AbstractContextManager]


def bind_guest_posting(operations: GuestPosting, open_scope, open_post_scope) -> None:
    global _operations, _open_scope, _open_post_scope
    _operations, _open_scope, _open_post_scope = operations, open_scope, open_post_scope


def signed_in_person(db, authorization):
    """The signed-in person's email, resolved at most once and only when a rule asks for it."""
    resolved = []

    def person():
        if not resolved:
            from app.access import resolve_current_user

            user = resolve_current_user(db, authorization) if authorization else None
            resolved.append(user.email.strip().lower() if user else None)
        return resolved[0]

    return person


def _delivered(post):
    """A post the room refused (EventRejected) is not delivered, as a 502 says today."""
    from openagents.core.onm_mods import EventRejected

    try:
        return asyncio.run(post)
    except EventRejected as exc:
        raise NotDelivered() from exc


def post_as_guest(db, token, session, authorization, content, key) -> GuestPost | SavedReceipt:
    from app.models import Workspace

    person = signed_in_person(db, authorization)
    with _open_scope(db, ""):
        link = _operations.open_link(token, person)
    workspace = db.get(Workspace, link.workspace)
    with _open_post_scope(db, link.workspace, token=workspace.password_hash, collect_notices=True):
        return _delivered(_operations.post_as_guest(link, session, person, content, key))


def post_as_link_owner(db, workspace, room, owner_name, content, key) -> GuestPost | SavedReceipt:
    with _open_post_scope(db, str(workspace.id), token=workspace.password_hash, collect_notices=True):
        room = LinkOwnerRoom(str(workspace.id), room, bool(workspace.password_hash), bool(workspace.require_login))
        return _delivered(_operations.post_as_link_owner(room, owner_name, content, key))
