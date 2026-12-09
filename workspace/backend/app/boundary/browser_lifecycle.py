"""Bind Browser's lifecycle operations to a request's database session and event credential."""

from app.boundary.owned_change_recording import may_record_change
from app.business.browser import (
    BrowserCaller, BrowserLifecyclePort, PreviewPublisher, Reconnected, ReconnectRequest, SavedContext,
)

_operation: BrowserLifecyclePort


def bind_browser_lifecycle(operation: BrowserLifecyclePort, open_scope) -> None:
    global _operation, _open_scope
    _operation, _open_scope = operation, open_scope


def _caller(db, workspace, token) -> BrowserCaller:
    # The event credential is the request's Workspace token, else the shared Workspace credential.
    return BrowserCaller(may_record_change(db, workspace, token or workspace.password_hash))


async def reconnect_tab(db, workspace, tab_id, request: ReconnectRequest) -> Reconnected:
    # A reconnect records no event, so its caller's event credential is not read.
    with _open_scope(db, str(workspace.id)):
        return await _operation.reconnect_tab(BrowserCaller(False), tab_id, request)


async def close_tab(db, workspace, tab_id, token) -> bool | None:
    caller = _caller(db, workspace, token)
    with _open_scope(db, str(workspace.id)):
        return await _operation.close_tab(caller, tab_id)


async def save_context(db, workspace, tab_id, name, token) -> SavedContext:
    caller = _caller(db, workspace, token)
    with _open_scope(db, str(workspace.id)):
        return await _operation.save_context(caller, tab_id, name)


async def close_agent_tabs_on(db, workspace, by_agent: bool, url: str, token) -> list[str]:
    """An agent's live preview closes the agents' tabs on its site; a person's closes nothing."""
    publisher = PreviewPublisher(by_agent)
    if not publisher.is_agent:
        return await _operation.close_agent_tabs_on(BrowserCaller(False), publisher, url)
    caller = _caller(db, workspace, token)
    with _open_scope(db, str(workspace.id)):
        return await _operation.close_agent_tabs_on(caller, publisher, url)
