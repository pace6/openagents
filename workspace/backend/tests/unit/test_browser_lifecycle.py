"""Reopen, replace, close and save a browser tab, and the live preview's tidy, with in-memory ports."""

from dataclasses import dataclass, replace
from urllib.parse import urlsplit

import pytest

from app.business.browser import (
    BrowserCaller, BrowserKeyRefused, BrowserLifecycle, BrowserOpenFailed, BrowserPage, BrowserRefused,
    CloseOutcome, OpenedSession, PreviewPublisher, ReconnectRequest, TabView, Tombstone, UnsafeTarget,
)
from app.business.owned_changes import BrowserChange, BrowserChangeKind, BrowserChanges
from app.net_security import origin_of

TAB = "tab-1"
ERROR_PAGE = "chrome-error://chromewebdata/"
# The provider's URL guard refuses these, as the router's open does.
UNSAFE = ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings/", "http://127.0.0.1/")


@dataclass
class Row:
    id: str = TAB
    status: str = "active"
    session_id: str | None = "old-session"
    context_id: str | None = None
    url: str | None = "https://example.com/editor"
    title: str | None = "Editor"
    created_by: str = "human:user"
    live_url: str | None = None
    artifact_channels: tuple = ()
    last_error: str | None = None
    stamp: tuple | None = None
    outcome: CloseOutcome | None = None
    close_attempts: int = 0


def saved(name="Saved", provider="saved-context"):
    return {"name": name, "provider": provider, "domain": None, "active": True}


class MemoryWork:
    def __init__(self, log):
        self.log = log
        self.marked = False
        self.commits = 0
        self.rollbacks = 0
        self.effects = []

    def after_commit(self, effect):
        self.effects.append(effect)
        self.write()

    def open(self):
        self.marked = False

    def write(self):
        self.marked = True

    def commit(self):
        if self.marked:
            self.commits += 1
            self.log.append("commit")
        self.marked = False

    def rollback(self):
        self.marked = False
        self.rollbacks += 1


class MemoryTabs:
    def __init__(self, log, *rows, contexts=None):
        self.log = log
        self.rows = {row.id: row for row in rows}
        self.contexts = dict(contexts or {})
        self.tombstones = []
        self.usage = []

    def _view(self, row):
        return TabView(row.id, row.status, row.session_id, row.context_id, row.url, row.title,
                       urlsplit(row.url or "").hostname, row.created_by, row.close_attempts)

    def tab(self, tab_id):
        row = self.rows.get(tab_id)
        return None if row is None else self._view(row)

    def lock(self, tab_id):
        if tab_id not in self.rows:
            raise BrowserRefused(404, "Browser tab not found", detail=True)
        return self._view(self.rows[tab_id])

    def current(self, tab_id):
        row = self.rows[tab_id]
        return row.session_id, row.status

    def context_open_elsewhere(self, tab_id, context_id):
        return any(row.id != tab_id and row.context_id == context_id and row.status == "active"
                   for row in self.rows.values())

    def provider_context(self, context_id):
        context = self.contexts.get(context_id)
        return context["provider"] if context and context["active"] else None

    def context_named(self, name):
        return any(context["name"] == name and context["active"] for context in self.contexts.values())

    def taken_names(self, base):
        return {context["name"] for context in self.contexts.values()
                if context["active"] and context["name"].startswith(base)}

    def add_context(self, tab_id, name, provider_context, domain, *, attach):
        context_id = f"context-{len(self.contexts) + 1}"
        self.contexts[context_id] = {"name": name, "provider": provider_context, "domain": domain, "active": True}
        self.rows[tab_id].context_id = context_id
        self.log.append(("add_context", context_id, attach))
        return context_id

    def swap(self, tab_id, expected_session_id, expected_status, session_id, live_url):
        row = self.rows[tab_id]
        if (row.session_id, row.status) != (expected_session_id, expected_status):
            raise BrowserRefused(409, "Browser session changed. Refresh before replacing it.", detail=True)
        row.session_id, row.live_url = session_id, live_url

    def stamp(self, tab_id, key, source):
        self.rows[tab_id].stamp = (key, source)

    def show(self, tab_id, url, title):
        row = self.rows[tab_id]
        row.url = row.url if url is None else url
        row.title = row.title if title is None else title

    def reopened(self, tab_id, last_error):
        row = self.rows[tab_id]
        row.status, row.last_error = "active", last_error

    def start_usage(self, tab_id, session_id, opened_by):
        self.usage.append(("start", tab_id, session_id, opened_by))

    def close(self, tab_id):
        self.rows[tab_id].status = "closed"

    def end_usage(self, tab_id):
        self.usage.append(("end", tab_id))

    def close_outcome(self, tab_id, outcome):
        self.rows[tab_id].outcome = outcome

    def tombstone(self, tab_id, tombstone):
        if self.rows[tab_id].session_id:
            self.tombstones.append((self.rows[tab_id].session_id, tombstone))

    def agent_tabs_on(self, url):
        return [row.id for row in self.rows.values() if row.status == "active"
                and row.created_by.startswith("openagents:") and origin_of(row.url) == origin_of(url)]


class MemoryBrowser:
    def __init__(self, log, *, cloud=False, opened=None, open_error=None, released=(True, None),
                 context="provider-context", context_error=None, page=BrowserPage("https://example.com/", "Example")):
        self.log = log
        self.cloud = cloud
        self.opened = opened or OpenedSession("https://example.com/", "Example", (), "new-session", "new-link")
        self.open_error = open_error
        self.released = released
        self.context = context
        self.context_error = context_error
        self.page = page

    def calls(self, name):
        return [call[1:] for call in self.log if isinstance(call, tuple) and call[0] == name]

    async def open(self, tab_id, url, provider_context, key):
        self.log.append(("open", tab_id, url, provider_context, key))
        if url in UNSAFE:
            raise UnsafeTarget("URL scheme is not allowed", "BLOCKED_SCHEME")
        if self.open_error:
            raise self.open_error
        return self.opened

    async def close(self, tab_id, session_id, key):
        self.log.append(("close", tab_id, session_id, key))
        return self.released

    async def create_context(self, session_id, tab_id):
        self.log.append(("create_context", session_id, tab_id))
        if self.context_error:
            raise self.context_error
        return self.context

    async def reconnect(self, tab_id, session_id, key):
        self.log.append(("reconnect", tab_id, session_id, key))

    async def connect(self, tab_id, session_id, key):
        self.log.append(("connect", tab_id, session_id, key))
        return self.page

    def is_cloud(self, key):
        return self.cloud

    def forget(self, tab_id):
        self.log.append(("forget", tab_id))


class MemoryKeys:
    def __init__(self, key="test-key", source="global", rotated=False):
        self.key, self.source, self.rotated = key, source, rotated

    async def workspace_key(self):
        return self.key, self.source

    def tab_key(self, tab_id):
        if self.rotated:
            raise BrowserKeyRefused(f"credential_mismatch: tab {tab_id}: workspace BF key was rotated; "
                                    "refusing to operate on the old session with the new key")
        return self.key


class MemoryEvents:
    def __init__(self, log, fail=False):
        self.log = log
        self.fail = fail

    def record_change(self, change):
        if self.fail:
            raise RuntimeError("browser event rejected")
        self.log.append(("event", change))


def lifecycle(*rows, contexts=None, keys=None, fail_event=False, **browser):
    log = []
    work = MemoryWork(log)
    tabs = MemoryTabs(log, *rows, contexts=contexts)
    provider = MemoryBrowser(log, **browser)
    operation = BrowserLifecycle(work, tabs, provider, keys or MemoryKeys(),
                                 BrowserChanges(work, MemoryEvents(log, fail_event)))
    return operation, tabs, provider, work, log


def events(log):
    return [entry[1] for entry in log if isinstance(entry, tuple) and entry[0] == "event"]


ALLOWED, REFUSED = BrowserCaller(True), BrowserCaller(False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("row", "request_", "context_error", "status", "text"), [
    (Row(status="closed", session_id=None), ReconnectRequest(False, False, None), None, 404, "Tab not found"),
    (Row(context_id="context-1"), ReconnectRequest(False, False, None), None, 400, "unsaved"),
    (Row(context_id="context-1"), ReconnectRequest(False, True, "old-closed-session"), None, 409, "session changed"),
    (Row(session_id="saved-session"), ReconnectRequest(False, True, "saved-session"), RuntimeError("unavailable"),
     400, "Could not save the current browser session"),
], ids=["closed-without-reopen", "unconfirmed", "stale-session", "legacy-save-fails"])
async def test_reconnect_refusal_replaces_nothing(row, request_, context_error, status, text):
    operation, tabs, provider, work, _ = lifecycle(row, contexts={"context-1": saved()}, cloud=True,
                                                   context_error=context_error)
    session = row.session_id
    with pytest.raises(BrowserRefused) as refused:
        await operation.reconnect_tab(REFUSED, TAB, request_)
    assert (refused.value.status, refused.value.detail) == (status, status == 409)
    assert text in refused.value.message
    assert not provider.calls("close") and not provider.calls("open")
    assert tabs.rows[TAB].session_id == session and work.commits == 0


REPLACED = {
    "reopen-closed": dict(
        row=Row(status="closed", session_id=None, context_id="context-1", created_by="openagents:agent-alpha",
                artifact_channels=("browser-demo",)),
        contexts={"context-1": saved(provider="bf-saved")}, request=ReconnectRequest(True, False, None),
        keys=MemoryKeys(None, None), cloud=False, released=(True, None),
        opened=OpenedSession("https://example.com", "Example Domain", (), "new-session", "new-link"),
        open_call=("https://example.com/editor", "bf-saved", None), closed=[], tombstones=[],
        usage=[("start", TAB, "new-session", "human:user")], warning=None),
    "replace-saved-login": dict(
        row=Row(session_id="saved-session", context_id="context-1"),
        contexts={"context-1": saved(provider="bf-saved-context")},
        request=ReconnectRequest(False, True, "saved-session"), keys=MemoryKeys(), cloud=True, released=(True, None),
        opened=OpenedSession("https://example.com", "Example", (), "resumed-session", "link"),
        open_call=("https://example.com/editor", "bf-saved-context", "test-key"), closed=["saved-session"],
        tombstones=[], usage=[], warning=None),
    "error-page": dict(
        row=Row(session_id="dead-session", context_id="context-1", url=ERROR_PAGE),
        contexts={"context-1": saved(provider="saved-cookies")},
        request=ReconnectRequest(False, True, "dead-session"), keys=MemoryKeys(), cloud=True, released=(True, None),
        opened=OpenedSession("about:blank", "", (), "replacement-session", "https://example.com/live"),
        open_call=("about:blank", "saved-cookies", "test-key"), closed=["dead-session"], tombstones=[], usage=[],
        warning="previous page failed"),
    "old-close-fails": dict(
        row=Row(session_id="sess-old", context_id="context-1"), contexts={"context-1": saved(provider="bf-context")},
        request=ReconnectRequest(False, True, "sess-old"), keys=MemoryKeys(), cloud=True,
        released=(False, "HTTP 502 closing session"),
        opened=OpenedSession("https://example.com", "Example", (), "sess-new", None),
        open_call=("https://example.com/editor", "bf-context", "test-key"), closed=["sess-old"],
        tombstones=[("sess-old", Tombstone(
            "HTTP 502 closing session", created_by="system:orphaned-session", status="closed",
            close_status="close_failed", session_closed=False, close_attempts=1))], usage=[], warning=None),
    "old-close-confirmed": dict(
        row=Row(session_id="sess-old", context_id="context-1"), contexts={"context-1": saved(provider="bf-context")},
        request=ReconnectRequest(False, True, "sess-old"), keys=MemoryKeys(), cloud=True, released=(True, None),
        opened=OpenedSession("https://example.com", "Example", (), "sess-new", None),
        open_call=("https://example.com/editor", "bf-context", "test-key"), closed=["sess-old"], tombstones=[],
        usage=[], warning=None),
    # The new mapping is the creation answer's, even when the provider reports an initialization warning.
    "created-identity": dict(
        row=Row(session_id="current-session", context_id="context-1"),
        contexts={"context-1": saved(provider="saved-context")},
        request=ReconnectRequest(False, True, "current-session"), keys=MemoryKeys("test-only-key", "workspace"),
        cloud=True, released=(True, None),
        opened=OpenedSession("https://example.com/editor", "Restored editor", (), "created-session", "created-link"),
        open_call=("https://example.com/editor", "saved-context", "test-only-key"), closed=["current-session"],
        tombstones=[], usage=[], warning=None),
    "created-identity-init-warning": dict(
        row=Row(session_id="current-session", context_id="context-1"),
        contexts={"context-1": saved(provider="saved-context")},
        request=ReconnectRequest(False, True, "current-session"), keys=MemoryKeys("test-only-key", "workspace"),
        cloud=True, released=(True, None),
        opened=OpenedSession("https://example.com/editor", "", ("navigation_failed: initialization timeout",),
                             "created-session", "created-link"),
        open_call=("https://example.com/editor", "saved-context", "test-only-key"), closed=["current-session"],
        tombstones=[], usage=[], warning="navigation_failed"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", REPLACED.values(), ids=REPLACED.keys())
async def test_reconnect_opens_a_new_session_on_the_saved_context(case):
    row = case["row"]
    operation, tabs, provider, work, _ = lifecycle(
        replace(row), contexts=case["contexts"], keys=case["keys"], cloud=case["cloud"], released=case["released"],
        opened=case["opened"])
    reconnected = await operation.reconnect_tab(REFUSED, TAB, case["request"])
    after = tabs.rows[TAB]
    assert provider.calls("open") == [(TAB, *case["open_call"])]
    assert [call[1] for call in provider.calls("close")] == case["closed"]
    assert (after.status, after.session_id, after.live_url) == (
        "active", case["opened"].session_id, case["opened"].live_url)
    assert after.stamp == (case["keys"].key, case["keys"].source)
    assert (after.id, after.context_id, after.created_by, after.artifact_channels) == (
        row.id, row.context_id, row.created_by, row.artifact_channels)
    assert len(tabs.contexts) == 1 and not provider.calls("create_context")
    assert tabs.tombstones == case["tombstones"] and tabs.usage == case["usage"]
    if case["warning"]:
        assert case["warning"] in after.last_error and any(case["warning"] in w for w in reconnected.warnings)
    else:
        assert after.last_error is None and reconnected.warnings == ()
    assert work.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [None, *UNSAFE], ids=["reopen-offline", *UNSAFE])
async def test_reconnect_open_failure_keeps_the_tab(url):
    if url is None:
        row, request_ = Row(status="closed", session_id=None), ReconnectRequest(True, False, None)
    else:
        row, request_ = Row(session_id="dead-session", context_id="context-1", url=url), \
            ReconnectRequest(False, True, "dead-session")
    operation, tabs, provider, work, _ = lifecycle(row, contexts={"context-1": saved(provider="saved-cookies")},
                                                   cloud=True, open_error=RuntimeError("offline"))
    if url is None:
        with pytest.raises(BrowserOpenFailed, match="offline"):
            await operation.reconnect_tab(REFUSED, TAB, request_)
        assert tabs.rows[TAB].status == "closed"
    else:
        with pytest.raises(BrowserRefused) as refused:
            await operation.reconnect_tab(REFUSED, TAB, request_)
        assert (refused.value.status, refused.value.detail) == (400, False) and refused.value.error_code
        assert tabs.rows[TAB].session_id == "dead-session"
    assert len(provider.calls("open")) == 1
    assert not tabs.usage and work.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("row", "keys", "released", "outcome", "preserved"), [
    (Row(session_id="sess-ok"), MemoryKeys(), (True, None), CloseOutcome("closed", None, 1), False),
    (Row(session_id="sess-fail"), MemoryKeys(), (False, "HTTP 502 closing session"),
     CloseOutcome("close_failed", "HTTP 502 closing session", 1), False),
    (Row(session_id="sess-old"), MemoryKeys("rotated-new-key", "workspace", rotated=True), (True, None),
     "credential_mismatch", False),
    (Row(session_id="sess-1", context_id="context-1"), MemoryKeys(), (True, None), CloseOutcome("closed", None, 1),
     True),
], ids=["released", "release-failed", "rotated-key", "saved-context"])
async def test_close_records_the_provider_outcome(row, keys, released, outcome, preserved):
    operation, tabs, provider, work, log = lifecycle(row, contexts={"context-1": saved()}, keys=keys,
                                                     released=released)
    assert await operation.close_tab(ALLOWED, TAB) is preserved
    after = tabs.rows[TAB]
    assert after.status == "closed" and tabs.usage == [("end", TAB)]
    if keys.rotated:
        assert not provider.calls("close") and provider.calls("forget") == [(TAB,)]
        assert (after.outcome.status, after.outcome.attempts) == ("close_failed", 1)
        assert outcome in after.outcome.error
        assert "rotated-new-key" not in after.outcome.error
    else:
        assert provider.calls("close") == [(TAB, row.session_id, "test-key")]
        assert after.outcome == outcome
    assert tabs.contexts["context-1"]["active"]
    payload = {"tab_id": TAB, **({"context_id": "context-1", "persistent": True} if preserved else {})}
    assert events(log) == [BrowserChange(type=BrowserChangeKind.TAB_CLOSED, source="system", target="core",
                                         payload=payload, id=events(log)[0].id, timestamp=events(log)[0].timestamp)]
    assert log.index("commit") < log.index(("event", events(log)[0]))
    assert work.commits == 2


@pytest.mark.asyncio
async def test_close_survives_a_rejected_close_event():
    operation, tabs, _, work, log = lifecycle(Row(), fail_event=True)
    assert await operation.close_tab(ALLOWED, TAB) is False
    assert tabs.rows[TAB].status == "closed" and tabs.rows[TAB].outcome == CloseOutcome("closed", None, 1)
    assert work.commits == 1 and work.rollbacks == 1 and not events(log)


@pytest.mark.asyncio
@pytest.mark.parametrize(("row", "cloud", "provider_context"), [
    (Row(session_id=None, url="https://linkedin.com/feed"), False, None),
    (Row(session_id="current-session"), True, "saved-context"),
], ids=["local", "cloud-keeps-the-editor"])
async def test_save_context_links_the_tab_and_stages_its_event(row, cloud, provider_context):
    operation, tabs, provider, work, log = lifecycle(row, cloud=cloud, context="saved-context",
                                                     page=BrowserPage(row.url, "Editor"))
    saved_context = await operation.save_context(ALLOWED, TAB, "LinkedIn Account")
    domain = urlsplit(row.url).hostname
    assert tabs.contexts[saved_context.context_id] == {
        "name": "LinkedIn Account", "provider": provider_context, "domain": domain, "active": True}
    assert tabs.rows[TAB].context_id == saved_context.context_id
    assert tabs.rows[TAB].session_id == row.session_id
    assert not provider.calls("open") and not provider.calls("close")
    assert provider.calls("create_context") == ([("current-session", TAB)] if cloud else [])
    (event,) = events(log)
    assert (event.type, event.source, event.target, event.visibility) == (
        BrowserChangeKind.CONTEXT_CREATED, "human:user", "core", "channel")
    assert event.payload == {"context_id": saved_context.context_id, "name": "LinkedIn Account", "tab_id": TAB,
                             "domain": domain}
    # Nothing is published on the Workspace's event channel after the commit.
    assert log[-1] == "commit" and work.commits == 1 and work.effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("row", "caller", "fail_event", "refusal"), [
    (Row(context_id="context-1"), ALLOWED, False, (400, "already persistent")),
    (Row(), ALLOWED, False, (400, "already exists")),
    (Row(session_id=None), REFUSED, False, None),
    (Row(), ALLOWED, True, RuntimeError),
], ids=["already-persistent", "duplicate-name", "event-credential-refused", "event-append-fails"])
async def test_save_context_refusal_saves_nothing(row, caller, fail_event, refusal):
    operation, tabs, provider, work, log = lifecycle(
        row, contexts={"context-1": saved(name="My Account")}, fail_event=fail_event, cloud=refusal is None)
    if refusal is None:
        # The answer is a success, but neither the context nor its event is committed.
        await operation.save_context(caller, TAB, "Rejected context")
        assert provider.calls("create_context") == [(None, TAB)]
    elif refusal is RuntimeError:
        with pytest.raises(RuntimeError, match="browser event rejected"):
            await operation.save_context(caller, TAB, "Uncommitted context")
    else:
        with pytest.raises(BrowserRefused) as refused:
            await operation.save_context(caller, TAB, "My Account")
        assert refused.value.status == refusal[0] and refusal[1] in refused.value.message
    assert work.commits == 0 and not events(log)


@pytest.mark.asyncio
async def test_an_agents_live_preview_closes_the_agents_tabs_on_its_site():
    same = Row(id="same", url="https://ray-retired-actual-advocate.trycloudflare.com/blog",
               created_by="openagents:agent-alpha")
    person = Row(id="person", url="https://ray-retired-actual-advocate.trycloudflare.com/",
                 created_by="human:mia@acme.test")
    other = Row(id="other", url="https://example.com/", created_by="openagents:agent-alpha")
    operation, tabs, provider, _, _ = lifecycle(same, person, other)
    closed = await operation.close_agent_tabs_on(
        ALLOWED, PreviewPublisher(True), "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html")
    assert closed == ["same"]
    assert [tabs.rows[name].status for name in ("same", "person", "other")] == ["closed", "active", "active"]
    assert len(provider.calls("close")) == 1
