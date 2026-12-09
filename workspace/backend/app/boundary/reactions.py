"""Open the HTTP caller's session for reaction operations."""

from contextlib import contextmanager

from app.business.reactions import ReactionPort


_operations: ReactionPort


def bind_reactions(operations: ReactionPort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def reaction_operations(db, workspace_id, **scope):
    with _open_scope(db, workspace_id, **scope):
        yield _operations
