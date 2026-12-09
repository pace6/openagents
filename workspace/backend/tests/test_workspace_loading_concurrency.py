"""Database contention must not stop the event loop serving workspace loads."""

import asyncio
import sqlite3
import threading

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.pool import QueuePool

from app.database import get_db
from app.routers import browser, cloud_agents, events, knowledge, model_access, notifications, shares, workspaces


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/v1/notifications?network=missing", None),
    ("POST", "/v1/notifications", {
        "network": "missing", "source": "test", "title": "t", "message": "m",
    }),
    ("GET", "/v1/notifications/missing", None),
    ("PATCH", "/v1/notifications/missing/read", None),
    ("PATCH", "/v1/notifications/read-all?network=missing", None),
    ("DELETE", "/v1/notifications/missing", None),
    ("GET", "/v1/knowledge?network=missing", None),
    ("GET", "/v1/knowledge/missing", None),
    ("GET", "/v1/knowledge/by-slug/missing?network=missing", None),
    ("GET", "/v1/browser/tabs?network=missing", None),
    ("GET", "/v1/cloud-agents?network=missing", None),
    ("POST", "/v1/cloud-agents/test/models", {"network": "missing"}),
    ("POST", "/v1/model-access/missing/probe", {"network": "missing"}),
    ("POST", "/v1/model-probe", {"network": "missing", "provider": "openai", "api_key": "test"}),
    ("GET", "/v1/events/stream?network=missing", None),
    ("POST", "/v1/workspaces/missing/presence", {"senderEmail": "test@example.com"}),
])
@pytest.mark.liveness
def test_pool_contention_allows_health_and_connection_release(method, path, body, monkeypatch):
    # A real blocking QueuePool reproduces the production wait without needing
    # PostgreSQL or a slow query. Exhaust its sole slot before sending requests.
    # Release the connection with an independent watchdog if the event loop is
    # blocked. A worker must not time out before that watchdog can release it.
    watchdog_timeout = 10
    pool = QueuePool(
        lambda: sqlite3.connect(":memory:", check_same_thread=False),
        pool_size=1, max_overflow=0, timeout=2 * watchdog_timeout,
    )
    waiting = threading.Event()

    class MissingRowSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

        def execute(self, *args, **kwargs):
            waiting.set()
            connection = pool.connect()
            connection.close()
            return self

        def scalar_one_or_none(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(events, "SessionLocal", MissingRowSession)
    app = FastAPI()
    for router in (notifications.router, knowledge.router, browser.router, cloud_agents.router, model_access.router, events.router, shares.router, workspaces.router):
        app.include_router(router)

    def session():
        yield MissingRowSession()

    app.dependency_overrides[get_db] = session

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    async def exercise():
        held = pool.connect()
        lease_lock = threading.Lock()
        watchdog_fired = threading.Event()

        def release_lease_on_deadline():
            with lease_lock:
                if held.is_valid:
                    watchdog_fired.set()
                    held.close()

        watchdog = threading.Timer(watchdog_timeout, release_lease_on_deadline)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            requests = [asyncio.create_task(client.request(method, path, json=body))
                        for _ in range(8)]
            watchdog.start()
            try:
                async def wait_for_checkout():
                    while not waiting.is_set():
                        await asyncio.sleep(0.001)

                await asyncio.wait_for(wait_for_checkout(), timeout=watchdog_timeout)
                assert (await client.get("/health")).status_code == 200
                with lease_lock:
                    assert not watchdog_fired.is_set(), "health waited for the held database connection"
                    assert held.is_valid
                    held.close()
                responses = await asyncio.gather(*requests)
                assert [r.status_code for r in responses] == [404] * 8
                assert pool.checkedout() == 0
            finally:
                watchdog.cancel()
                with lease_lock:
                    if held.is_valid:
                        held.close()
                await asyncio.gather(*requests, return_exceptions=True)
                watchdog.join()

    try:
        asyncio.run(exercise())
    finally:
        pool.dispose()
