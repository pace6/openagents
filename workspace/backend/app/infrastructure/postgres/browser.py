"""Browser tabs, saved contexts, usage and provider keys, in the operation's database session."""

import logging
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from app import browser as provider
from app.browser_creds import BrowserCredentialError, key_fingerprint, resolve_tab_key, resolve_workspace_key
from app.business.browser import BrowserKeyRefused, BrowserRefused, TabView
from app.infrastructure.postgres.conversations import _scope_state
from app.models import BrowserContext, BrowserTab, BrowserUsage, Workspace
from app.net_security import origin_of

logger = logging.getLogger(__name__)


def _session():
    store = _scope_state.get().store
    return store.db, store.workspace_id


def _host(url):
    try:
        return urlparse(url or "").hostname
    except Exception:
        return None


def _view(row: BrowserTab) -> TabView:
    return TabView(row.id, row.status, row.session_id, row.context_id, row.url, row.title, _host(row.url),
                   row.created_by, row.close_attempts)


def replace_session_mapping(db, tab, expected_session_id, expected_status, session_id, live_url) -> None:
    """CAS the mapping before any ORM assignment can flush over a newer one."""
    with db.no_autoflush:
        changed = db.execute(
            update(BrowserTab).where(
                BrowserTab.id == tab.id,
                BrowserTab.session_id == expected_session_id,
                BrowserTab.status == expected_status,
            ).values(session_id=session_id, live_url=live_url)
            .execution_options(synchronize_session=False)
        ).rowcount
    if changed != 1:
        raise BrowserRefused(409, "Browser session changed. Refresh before replacing it.", detail=True)
    # Refresh just the CAS fields; retain a newly saved context on this object.
    db.refresh(tab, attribute_names=["session_id", "live_url"])


class PostgresBrowserTabStore:
    def _row(self, tab_id) -> BrowserTab:
        db, _ = _session()
        return db.get(BrowserTab, tab_id)

    def tab(self, tab_id):
        row = self._row(tab_id)
        return None if row is None else _view(row)

    def lock(self, tab_id):
        """NOWAIT keeps an async worker from blocking its event loop while another request holds the row
        during provider I/O. Nothing commits until the lifecycle change is complete."""
        db, _ = _session()
        try:
            row = db.execute(
                select(BrowserTab).where(BrowserTab.id == tab_id)
                .execution_options(populate_existing=True).with_for_update(nowait=True)
            ).scalar_one_or_none()
        except OperationalError:
            db.rollback()
            raise BrowserRefused(409, "This browser is already being changed. Retry shortly.", detail=True)
        if row is None:
            raise BrowserRefused(404, "Browser tab not found", detail=True)
        # Creation includes several provider calls (each has a 60s I/O timeout).
        # Allow them to finish without releasing the lock mid-operation; keep
        # the ordinary application transaction limits unchanged.
        db.execute(text("SET LOCAL idle_in_transaction_session_timeout = 300000"))
        return _view(row)

    def current(self, tab_id):
        db, _ = _session()
        row = self._row(tab_id)
        db.refresh(row, attribute_names=["session_id", "status"])
        return row.session_id, row.status

    def context_open_elsewhere(self, tab_id, context_id):
        db, workspace_id = _session()
        return db.execute(select(BrowserTab).where(
            BrowserTab.workspace_id == workspace_id,
            BrowserTab.context_id == context_id,
            BrowserTab.status == "active",
            BrowserTab.id != tab_id,
        )).scalars().first() is not None

    def provider_context(self, context_id):
        db, workspace_id = _session()
        context = db.execute(
            select(BrowserContext)
            .where(BrowserContext.id == context_id)
            .where(BrowserContext.workspace_id == workspace_id)
            .where(BrowserContext.status == "active")
        ).scalar_one_or_none()
        return context.bb_context_id if context else None

    def context_named(self, name):
        db, workspace_id = _session()
        return db.execute(
            select(BrowserContext)
            .where(BrowserContext.workspace_id == workspace_id)
            .where(BrowserContext.name == name)
            .where(BrowserContext.status == "active")
        ).scalar_one_or_none() is not None

    def taken_names(self, base):
        db, workspace_id = _session()
        return set(db.execute(
            select(BrowserContext.name)
            .where(BrowserContext.workspace_id == workspace_id)
            .where(BrowserContext.status == "active")
            .where(BrowserContext.name.like(f"{base}%"))
        ).scalars().all())

    def add_context(self, tab_id, name, provider_context, domain, *, attach):
        db, workspace_id = _session()
        row = self._row(tab_id)
        context = BrowserContext(workspace_id=workspace_id, name=name, bb_context_id=provider_context, domain=domain,
                                 created_by=row.created_by, shared_with=[] if attach else (row.shared_with or []))
        if attach:
            with db.begin_nested():
                db.add(context)
                db.flush()
        else:
            db.add(context)
            db.flush()
        row.context_id = context.id
        if not attach:
            row.last_active_at = datetime.now(timezone.utc)
        return context.id

    def swap(self, tab_id, expected_session_id, expected_status, session_id, live_url):
        db, _ = _session()
        replace_session_mapping(db, self._row(tab_id), expected_session_id, expected_status, session_id, live_url)

    def stamp(self, tab_id, key, source):
        row = self._row(tab_id)
        row.bf_key_source = source if key else None
        row.bf_key_fingerprint = key_fingerprint(key)
        row.session_closed = False
        row.close_status = "open"
        row.close_attempts = 0
        row.last_close_error = None

    def show(self, tab_id, url, title):
        row = self._row(tab_id)
        if url is not None:
            row.url = url
        if title is not None:
            row.title = title

    def reopened(self, tab_id, last_error):
        row = self._row(tab_id)
        row.last_error = last_error
        row.status = "active"
        row.last_active_at = datetime.now(timezone.utc)

    def start_usage(self, tab_id, session_id, opened_by):
        db, workspace_id = _session()
        db.add(BrowserUsage(workspace_id=workspace_id, tab_id=tab_id, session_id=session_id, opened_by=opened_by))

    def close(self, tab_id):
        self._row(tab_id).status = "closed"

    def end_usage(self, tab_id):
        db, _ = _session()
        usage = db.execute(
            select(BrowserUsage)
            .where(BrowserUsage.tab_id == tab_id)
            .where(BrowserUsage.ended_at.is_(None))
        ).scalar_one_or_none()
        if usage:
            now = datetime.now(timezone.utc)
            usage.ended_at = now
            if usage.started_at:
                started = usage.started_at
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                usage.duration_seconds = int((now - started).total_seconds())

    def close_outcome(self, tab_id, outcome):
        """A failed or unknown close keeps session_closed False so the maintenance sweep retries."""
        row = self._row(tab_id)
        row.close_status = outcome.status
        row.session_closed = outcome.status != "close_failed"
        if outcome.attempts is None:
            return
        row.close_attempts = outcome.attempts
        row.last_close_attempt_at = datetime.now(timezone.utc)
        row.last_close_error = outcome.error

    def tombstone(self, tab_id, tombstone):
        db, _ = _session()
        row = self._row(tab_id)
        if not row.session_id:
            return
        now = datetime.now(timezone.utc)
        db.add(BrowserTab(
            id=str(uuid.uuid4()),
            workspace_id=row.workspace_id,
            url=row.url or "about:blank",
            title=row.title,
            status=tombstone.status,
            created_by=tombstone.created_by,
            shared_with=[],
            session_id=row.session_id,
            bf_key_source=row.bf_key_source,
            bf_key_fingerprint=row.bf_key_fingerprint,
            session_closed=tombstone.session_closed,
            close_status=tombstone.close_status,
            close_attempts=tombstone.close_attempts,
            last_close_attempt_at=now,
            last_close_error=tombstone.error,
            last_active_at=now,
        ))
        logger.warning("browser.session.orphaned tab=%s session=%s: %s", row.id, row.session_id, tombstone.error)

    def agent_tabs_on(self, url):
        db, workspace_id = _session()
        origin = origin_of(url)
        rows = db.execute(select(BrowserTab).where(
            BrowserTab.workspace_id == workspace_id, BrowserTab.status == "active",
            BrowserTab.created_by.like("openagents:%"))).scalars().all()
        return [row.id for row in rows if origin_of(row.url) == origin]


class PostgresBrowserKeys:
    async def workspace_key(self):
        db, workspace_id = _session()
        return await resolve_workspace_key(db.get(Workspace, workspace_id), db, provider.BROWSERFABRIC_API_KEY,
                                           provider.BrowserManager.provision_workspace_key)

    def tab_key(self, tab_id):
        db, workspace_id = _session()
        try:
            return resolve_tab_key(db.get(BrowserTab, tab_id), db.get(Workspace, workspace_id))
        except BrowserCredentialError as refused:
            raise BrowserKeyRefused(str(refused)) from refused
