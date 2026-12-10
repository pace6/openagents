"""Select the public-artifact driving entry and translate workspace credentials."""

from contextlib import contextmanager

from app.access import verify_workspace_access
from app.business.public_shares import PublicSharePort, PublicShareRefused
from app.boundary.access import resolve_viewer


_operations: PublicSharePort


def bind_public_shares(operations: PublicSharePort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def public_shares(db):
    with _open_scope(db, ""):
        yield _operations


@contextmanager
def artifact_request(db, network, kind, key, token, authorization, source_agent=None):
    """A public-link request's artifact and caller. It finds the artifact before it checks the Workspace
    credential (a refusal answers 401) and resolves the caller, and carries that resolved Access principal
    into the operation so the Access reads keep the request's cache. The share-host gate, response format,
    range rules and sandbox of the site, viewer and raw token routes stay with those routes.
    """
    with public_shares(db) as operations:
        located = operations.locate(network, kind, key)
    if not verify_workspace_access(located.workspace, token, authorization, db=db):
        raise PublicShareRefused(401, "Invalid workspace credentials")
    caller = resolve_viewer(db, located.workspace, token, authorization, agent_name=source_agent)
    with _open_scope(db, located.workspace_id, viewer=caller):
        yield operations, located
