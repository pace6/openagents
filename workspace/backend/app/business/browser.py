"""Reopen, replace, close and save a shared browser tab, and close agents' tabs a live preview replaces."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.owned_changes import BrowserChange, BrowserChangeKind, BrowserChangeRecording

logger = logging.getLogger(__name__)

ACTIVE = "active"
CLOSED = "closed"
BLANK_PAGE = "about:blank"
# Chromium shows this internal page after a failed navigation; it is not a target a tab can reopen on.
ERROR_PAGE = "chrome-error://chromewebdata/"
ERROR_PAGE_WARNING = "The previous page failed to load; navigate to a website to continue."
CONTEXT_SAVE_WARNING = "context_save_failed: retry saving this browser context"
REOPENED_BY = "human:user"
SESSION_CHANGED = "Browser session changed. Refresh before replacing it."


@dataclass(frozen=True)
class BrowserCaller:
    """Who asks for a lifecycle change. `may_record` is whether the request's event credential may record
    the change's event; Boundary decides it before the operation runs."""
    may_record: bool


@dataclass(frozen=True)
class PreviewPublisher:
    """Who published a live preview: only an agent's preview replaces agents' tabs."""
    is_agent: bool


@dataclass(frozen=True)
class ReconnectRequest:
    reopen: bool
    confirm_replace: bool
    expected_session_id: str | None


@dataclass(frozen=True)
class TabView:
    """A tab as the store holds it in this unit of work. `host` is the host name of `url`, None when the URL
    names none or cannot be read."""
    id: str
    status: str
    session_id: str | None
    context_id: str | None
    url: str | None
    title: str | None
    host: str | None
    created_by: str | None
    close_attempts: int | None


@dataclass(frozen=True)
class OpenedSession:
    url: str | None
    title: str | None
    warnings: tuple[str, ...]
    session_id: str | None
    live_url: str | None


@dataclass(frozen=True)
class BrowserPage:
    url: str | None
    title: str | None


@dataclass(frozen=True)
class CloseOutcome:
    """What a close leaves of the tab's session: "none" when it had none, "closed" when the provider released
    it, "close_failed" when the release failed or is unknown, which the maintenance sweep retries. `attempts`
    is the tab's release attempts with this one, None when there was nothing to release."""
    status: str
    error: str | None = None
    attempts: int | None = None


def close_outcome(session_id: str | None, attempts_so_far: int | None, released: bool,
                  error: str | None) -> CloseOutcome:
    if not session_id:
        return CloseOutcome("none")
    attempts = (attempts_so_far or 0) + 1
    if released:
        return CloseOutcome("closed", None, attempts)
    return CloseOutcome("close_failed", error or "unknown close failure", attempts)


@dataclass(frozen=True)
class Tombstone:
    """A closed row that keeps a replaced tab's unreleased session, so the maintenance sweep retries its release."""
    error: str
    created_by: str = "system:orphaned-session"
    status: str = CLOSED
    close_status: str = "close_failed"
    session_closed: bool = False
    close_attempts: int = 1


@dataclass(frozen=True)
class Reconnected:
    warnings: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class SavedContext:
    context_id: str


class BrowserRefused(Exception):
    """A refusal. `detail` marks the ones today's route answers as an HTTP error detail; `error_code` and
    `retry_after` are answered with it when set."""

    def __init__(self, status: int, message: str, *, detail: bool = False, error_code: str | None = None,
                 retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail
        self.error_code = error_code
        self.retry_after = retry_after


class BrowserOpenFailed(Exception):
    """The provider could not open the reopened or replacing session; the tab stays as it was."""

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


class UnsafeTarget(Exception):
    """The provider refuses the URL a session would open on."""

    def __init__(self, message: str, code: str | None):
        super().__init__(message)
        self.code = code


class BrowserKeyRefused(Exception):
    """A tab's stored provider credential is missing or no longer the one its session was created with.
    The text is "<reason>: <detail>" and never holds key material."""


class BrowserTabStore(Protocol):
    def tab(self, tab_id: str) -> TabView | None:
        """The tab as held in this unit of work, None when it does not exist."""
        ...

    def lock(self, tab_id: str) -> TabView:
        """Re-read the tab and hold it for this unit of work, without waiting for another holder.
        Refuses a held tab (409) and a missing one (404)."""
        ...

    def current(self, tab_id: str) -> tuple[str | None, str]:
        """The held tab's session id and status, read again."""
        ...

    def context_open_elsewhere(self, tab_id: str, context_id: str) -> bool:
        """Whether another active tab of the Workspace uses the saved context."""
        ...

    def provider_context(self, context_id: str) -> str | None:
        """The provider's id of the Workspace's active saved context, None when it is not active or has none."""
        ...

    def context_named(self, name: str) -> bool:
        """Whether the Workspace has an active saved context with this name."""
        ...

    def taken_names(self, base: str) -> set[str]:
        """The names of the Workspace's active saved contexts that start with `base`."""
        ...

    def add_context(self, tab_id: str, name: str, provider_context: str | None, domain: str | None, *,
                    attach: bool) -> str:
        """Add a saved context and link the tab to it; return its id. With `attach`, the context is added in a
        savepoint and shared with no one; otherwise it is flushed in the unit of work, shared as the tab is,
        and the tab is marked active now."""
        ...

    def swap(self, tab_id: str, expected_session_id: str | None, expected_status: str, session_id: str | None,
             live_url: str | None) -> None:
        """Replace the tab's session and live link only while it still has the expected session and status.
        Refuses otherwise (409)."""
        ...

    def stamp(self, tab_id: str, key: str | None, source: str | None) -> None:
        """Record the credential a new session was created with (its source and fingerprint) and mark the
        session open."""
        ...

    def show(self, tab_id: str, url: str | None, title: str | None) -> None:
        """Set the tab's URL and title; a None leaves that one as it is."""
        ...

    def reopened(self, tab_id: str, last_error: str | None) -> None:
        """Mark the tab active and active now, with its last error."""
        ...

    def start_usage(self, tab_id: str, session_id: str | None, opened_by: str) -> None: ...

    def close(self, tab_id: str) -> None:
        """Mark the tab closed."""
        ...

    def end_usage(self, tab_id: str) -> None:
        """End the tab's open usage record, with its duration."""
        ...

    def close_outcome(self, tab_id: str, outcome: CloseOutcome) -> None:
        """Record the close's outcome, and the time of a release attempt."""
        ...

    def tombstone(self, tab_id: str, tombstone: Tombstone) -> None:
        """Add the tombstone of the tab's current session, which was not released, with the session, its key's
        source and fingerprint, and the tab's Workspace, URL and title."""
        ...

    def agent_tabs_on(self, url: str) -> list[str]:
        """The ids of the Workspace's active agents' tabs on the same origin as `url`."""
        ...


class BrowserProvider(Protocol):
    async def open(self, tab_id: str, url: str, provider_context: str | None, key: str | None) -> OpenedSession:
        """Open a new session for the tab. Raises UnsafeTarget for a URL the provider may not open."""
        ...

    async def close(self, tab_id: str, session_id: str | None, key: str | None) -> tuple[bool, str | None]:
        """Release a session: whether it is released, and the error when it is not."""
        ...

    async def create_context(self, session_id: str | None, tab_id: str) -> str: ...

    async def reconnect(self, tab_id: str, session_id: str, key: str | None) -> None:
        """Bind the tab to its saved session in this worker."""
        ...

    async def connect(self, tab_id: str, session_id: str | None, key: str | None) -> BrowserPage | None:
        """Bind the tab to its session and probe it: its page, or None when it is not alive."""
        ...

    def is_cloud(self, key: str | None) -> bool: ...

    def forget(self, tab_id: str) -> None:
        """Drop this worker's session, live link and key for the tab."""
        ...


class BrowserKeys(Protocol):
    async def workspace_key(self) -> tuple[str | None, str | None]:
        """The key new sessions are created with and its source; provisioning a key commits."""
        ...

    def tab_key(self, tab_id: str) -> str | None:
        """The key the tab's session was created with. Raises BrowserKeyRefused when it is missing or rotated."""
        ...


def default_context_name(host: str | None, title: str | None) -> str:
    """A saved context's name when none is given: the host without "www.", else the title, else "New tab"."""
    if host:
        return host[4:] if host.startswith("www.") else host
    if title:
        return title[:80]
    return "New tab"


def unique_context_name(wanted: str | None, taken: Callable[[str], set[str]]) -> str:
    """`wanted`, or `wanted (2)`, `wanted (3)`… — whichever no active saved context has."""
    base = (wanted or "").strip()[:80] or "Tab"
    names = taken(base)
    if base not in names:
        return base
    n = 2
    while f"{base} ({n})" in names:
        n += 1
    return f"{base} ({n})"


class BrowserLifecycle:
    def __init__(self, work: UnitOfWork, store: BrowserTabStore, provider: BrowserProvider, keys: BrowserKeys,
                 changes: BrowserChangeRecording):
        self.work = work
        self.store = store
        self.provider = provider
        self.keys = keys
        self.changes = changes

    async def reconnect_tab(self, caller: BrowserCaller, tab_id: str, request: ReconnectRequest) -> Reconnected:
        self.work.open()
        tab = self.store.tab(tab_id)
        if tab is None or not self._reconnectable(tab, request):
            raise BrowserRefused(404, "Tab not found")
        # Provisioning may commit, so it comes before the lock.
        key, source = await self.keys.workspace_key()
        tab = self.store.lock(tab_id)
        if not self._reconnectable(tab, request):
            raise BrowserRefused(404, "Tab not found")
        was_closed = tab.status == CLOSED
        if request.reopen and not was_closed:
            return Reconnected()  # a concurrent reopen already completed
        if not was_closed and not request.confirm_replace:
            raise BrowserRefused(400, "Replacing this browser loses unsaved page content and JavaScript state. "
                                      "Use reactivate to retry, or explicitly confirm replacement.")
        if not was_closed and request.expected_session_id != tab.session_id:
            raise BrowserRefused(409, SESSION_CHANGED, detail=True)
        original = (tab.session_id, tab.status)
        if was_closed and tab.context_id and self.store.context_open_elsewhere(tab_id, tab.context_id):
            raise BrowserRefused(400, "This saved browser is already open in another tab")
        context_id = tab.context_id
        if not was_closed and tab.session_id and not tab.context_id:
            # Save a legacy tab's login before its session is replaced.
            try:
                old_key = self.keys.tab_key(tab_id)
                await self.provider.reconnect(tab_id, tab.session_id, old_key)
                context_id = await self._attach_context(tab)
            except Exception:
                raise BrowserRefused(400, "Could not save the current browser session. Retry before reconnecting "
                                          "to avoid losing login state.")
        self._still(tab_id, original)
        if tab.session_id:
            await self._release_replaced(tab_id, tab.session_id)
        provider_context = self.store.provider_context(context_id) if context_id else None
        self._still(tab_id, original)
        error_page = tab.url == ERROR_PAGE
        try:
            opened = await self.provider.open(tab_id, BLANK_PAGE if error_page else (tab.url or BLANK_PAGE),
                                              provider_context, key)
        except UnsafeTarget as refused:
            self._commit()  # keeps a tombstone of the released session
            raise BrowserRefused(400, str(refused), error_code=refused.code)
        except Exception as failure:
            self._commit()  # keeps a tombstone of the released session
            raise BrowserOpenFailed(failure)
        warnings = [*opened.warnings, *([ERROR_PAGE_WARNING] if error_page else [])]
        # The creation answer names the new session, not a worker's cache.
        self.store.swap(tab_id, *original, opened.session_id, opened.live_url)
        self.store.stamp(tab_id, key, source)
        self.store.show(tab_id, opened.url, opened.title)
        if not context_id and self.provider.is_cloud(key):
            try:
                await self._attach_context(self.store.tab(tab_id))
            except Exception:
                warnings.append(CONTEXT_SAVE_WARNING)
        self.store.reopened(tab_id, "; ".join(warnings) if warnings else None)
        if was_closed:
            self.store.start_usage(tab_id, opened.session_id, REOPENED_BY)
        self._commit()
        return Reconnected(tuple(warnings))

    async def close_tab(self, caller: BrowserCaller, tab_id: str) -> bool | None:
        """Close an active tab: None when it is not open, else whether its saved context survives."""
        tab = self.store.tab(tab_id)
        if tab is None or tab.status != ACTIVE:
            return None
        return await self._close(caller, tab_id)

    async def save_context(self, caller: BrowserCaller, tab_id: str, name: str) -> SavedContext:
        self.work.open()
        tab = self.store.tab(tab_id)
        if tab is None or tab.status != ACTIVE:
            raise BrowserRefused(404, "Tab not found")
        if tab.context_id:
            raise BrowserRefused(400, "Tab is already persistent")
        if self.store.context_named(name):
            raise BrowserRefused(400, f"A persistent context named '{name}' already exists")
        key, _ = await self.keys.workspace_key()
        provider_context = None
        if self.provider.is_cloud(key):
            try:
                session_id = await self._connect(tab_id)
                provider_context = await self.provider.create_context(session_id, tab_id)
            except BrowserRefused:
                raise
            except BrowserKeyRefused as refused:
                raise BrowserRefused(400, str(refused))
            except UnsafeTarget as refused:
                raise BrowserRefused(400, str(refused), error_code=refused.code)
            except Exception as failure:
                logger.error("Failed to create persistent context: %s", failure)
                raise BrowserRefused(500, "Failed to create persistent context")
        # Saving the login does not replace the live page; the context is used on a later reopen.
        context_id = self.store.add_context(tab_id, name, provider_context, tab.host, attach=False)
        change = BrowserChange(type=BrowserChangeKind.CONTEXT_CREATED, source=tab.created_by, target="core",
                               payload={"context_id": context_id, "name": name, "tab_id": tab_id, "domain": tab.host})
        # A refused event credential saves neither the context nor its event.
        if caller.may_record:
            self.changes.stage_browser_change(change)
            self.work.commit()
        return SavedContext(context_id)

    async def close_agent_tabs_on(self, caller: BrowserCaller, publisher: PreviewPublisher, url: str) -> list[str]:
        """Close the agents' tabs on the site an agent's live preview shows: the preview replaces them."""
        if not publisher.is_agent:
            return []
        closed = []
        for tab_id in self.store.agent_tabs_on(url):
            try:
                if await self._close(caller, tab_id) is not None:
                    closed.append(tab_id)
            except Exception as failure:  # the preview is saved; a stuck tab is swept later
                logger.warning("Could not close browser tab %s duplicating a live preview: %s", tab_id, failure)
        return closed

    async def _close(self, caller: BrowserCaller, tab_id: str) -> bool | None:
        self.work.open()
        tab = self.store.lock(tab_id)
        if tab.status != ACTIVE:
            return None
        self.store.close(tab_id)
        self.store.end_usage(tab_id)
        # A saved context survives; only the session is released.
        persistent = bool(tab.context_id)
        try:
            key = self.keys.tab_key(tab_id)
            released, error = await self.provider.close(tab_id, tab.session_id, key)
        except BrowserKeyRefused as refused:
            # Never touch the old session with a rotated key; the sweep reports it.
            released, error = False, str(refused)
            self.provider.forget(tab_id)
        self.store.close_outcome(tab_id, close_outcome(tab.session_id, tab.close_attempts, released, error))
        self._commit()
        payload = {"tab_id": tab_id}
        if persistent:
            payload.update(context_id=tab.context_id, persistent=True)
        if caller.may_record:
            try:
                self.changes.record_browser_change(BrowserChange(
                    type=BrowserChangeKind.TAB_CLOSED, source="system", target="core", payload=payload))
            except Exception as failure:
                logger.warning("tab.closed event failed for %s: %s", tab_id, failure)
        return persistent

    async def _connect(self, tab_id: str) -> str | None:
        """Adopt the tab's saved session without replacing it; refuse a tab no longer open or not alive."""
        session_id, status = self.store.current(tab_id)
        if status != ACTIVE:
            raise BrowserRefused(409, "This browser is no longer open. Refresh the browser list.", detail=True)
        key = self.keys.tab_key(tab_id) if session_id else None
        page = await self.provider.connect(tab_id, session_id, key)
        if page is None:
            raise BrowserRefused(503, "Browser temporarily unavailable. Its session has not been replaced. "
                                      "Retry; replacing a browser loses unsaved page content.",
                                 detail=True, retry_after="2")
        self.store.show(tab_id, page.url or None, page.title or None)
        return session_id

    async def _attach_context(self, tab: TabView) -> str | None:
        """Save the tab's session as a context, only after the provider saved it."""
        if tab.context_id or not tab.session_id:
            return tab.context_id
        provider_context = await self.provider.create_context(tab.session_id, tab.id)
        name = unique_context_name(default_context_name(tab.host, tab.title), self.store.taken_names)
        return self.store.add_context(tab.id, name, provider_context, tab.host, attach=True)

    async def _release_replaced(self, tab_id: str, session_id: str) -> None:
        """Release the old session with its own key; one not released becomes a tombstone the sweep retries."""
        try:
            old_key = self.keys.tab_key(tab_id)
            released, error = await self.provider.close(tab_id, session_id, old_key)
        except BrowserKeyRefused as refused:
            released, error = False, str(refused)
            self.provider.forget(tab_id)
        if not released:
            self.store.tombstone(tab_id, Tombstone(error or "close failed during reconnect"))

    def _still(self, tab_id: str, original: tuple[str | None, str]) -> None:
        if self.store.current(tab_id) != original:
            raise BrowserRefused(409, SESSION_CHANGED, detail=True)

    def _commit(self) -> None:
        self.work.write()
        self.work.commit()

    @staticmethod
    def _reconnectable(tab: TabView, request: ReconnectRequest) -> bool:
        return tab.status == ACTIVE or (request.reopen and tab.status == CLOSED)


class BrowserLifecyclePort(Protocol):
    async def reconnect_tab(self, caller: BrowserCaller, tab_id: str, request: ReconnectRequest) -> Reconnected: ...
    async def close_tab(self, caller: BrowserCaller, tab_id: str) -> bool | None: ...
    async def save_context(self, caller: BrowserCaller, tab_id: str, name: str) -> SavedContext: ...
    async def close_agent_tabs_on(self, caller: BrowserCaller, publisher: PreviewPublisher, url: str) -> list[str]: ...
