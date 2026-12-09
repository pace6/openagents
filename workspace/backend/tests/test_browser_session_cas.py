# -*- coding: utf-8 -*-
"""Checks of browser writes using an earlier session snapshot."""

import uuid
from datetime import datetime, timezone

import pytest


def _insert_close_failed_tab(engine, ws_id: str) -> str:
    from sqlalchemy.orm import Session
    from app.models import BrowserTab, Workspace
    tab_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(Workspace(id=ws_id, name="browser-test", slug=f"browser-{ws_id[:8]}", password_hash="x",
                              status="active", created_at=now))
        session.flush()
        session.add(BrowserTab(id=tab_id, workspace_id=ws_id, url="https://example.com", status="closed",
                               created_by="human:user", shared_with=[], session_id="sess-race",
                               session_closed=False, close_status="close_failed", close_attempts=0,
                               created_at=now, last_active_at=now))
        session.commit()
    return tab_id


def test_outcome_write_dropped_when_session_swapped(engine):
    """A persist/reconnect swap between claim and outcome invalidates the
    outcome CAS — the new session's state is never clobbered."""
    from sqlalchemy import text

    ws_id = str(uuid.uuid4())
    tab_id = _insert_close_failed_tab(engine, ws_id)

    with engine.begin() as conn:
        # Sweeper claims the row (session snapshot: sess-race)
        r = conn.execute(text(
            "UPDATE browser_tabs SET close_status='closing' "
            "WHERE id=:id AND close_status='close_failed' AND session_id='sess-race'"
        ), {"id": tab_id})
        assert r.rowcount == 1

    with engine.begin() as conn:
        # Meanwhile a reconnect swaps in a fresh session
        conn.execute(text(
            "UPDATE browser_tabs SET session_id='sess-new', close_status='open', session_closed=FALSE "
            "WHERE id=:id"
        ), {"id": tab_id})

    with engine.begin() as conn:
        # Sweeper writes its outcome with the stale snapshot — must be a no-op
        r = conn.execute(text(
            "UPDATE browser_tabs SET close_status='closed', session_closed=TRUE "
            "WHERE id=:id AND close_status='closing' AND session_id='sess-race'"
        ), {"id": tab_id})
        assert r.rowcount == 0

    from sqlalchemy import select
    from app.models import BrowserTab
    with engine.connect() as conn:
        row = conn.execute(select(BrowserTab.session_id, BrowserTab.close_status, BrowserTab.session_closed)
                           .where(BrowserTab.id == tab_id)).one()
        assert row.session_id == "sess-new"
        assert row.close_status == "open"
        assert row.session_closed is False


def test_recovery_mapping_cas_drops_stale_write(engine):
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from app.business.browser import BrowserRefused
    from app.infrastructure.postgres.browser import replace_session_mapping
    from app.models import BrowserTab

    tab_id = _insert_close_failed_tab(engine, str(uuid.uuid4()))
    with Session(engine, autoflush=False) as stale:
        tab = stale.get(BrowserTab, tab_id)
        with engine.begin() as conn:
            conn.execute(text("UPDATE browser_tabs SET session_id='current-session' WHERE id=:id"), {'id': tab_id})
        with pytest.raises(BrowserRefused) as exc:
            replace_session_mapping(stale, tab, 'sess-race', 'closed', 'stale-replacement', 'stale-link')
        assert exc.value.status == 409
        stale.rollback()
        assert stale.get(BrowserTab, tab_id).session_id == 'current-session'
