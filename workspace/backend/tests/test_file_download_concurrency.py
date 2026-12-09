"""A slow file lookup must not stall unrelated requests on the same worker."""

import asyncio
import threading
import time
from contextlib import nullcontext

import httpx
import pytest
from fastapi import FastAPI

from app.boundary import files as boundary
from app.business.files import FileReads
from app.database import get_db
from app.routers.files import router
from tests.fakes.files import MemoryAccess, MemoryContent, MemoryRecords


@pytest.fixture
def setup_database():
    """The route is bound to the memory Files ports."""


@pytest.mark.liveness
def test_slow_download_lookup_does_not_block_other_requests(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    records = MemoryRecords([])

    def locate(_file_id):
        started.set()
        assert release.wait(3), "test lookup was not released"
        return None

    monkeypatch.setattr(records, "by_id", locate)
    reads = FileReads(records, MemoryContent([]), MemoryAccess([]), lambda: 4096)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: None

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # The fallback releases even a regressed event-loop-blocking route;
            # latency is measured from before dispatch, not after loop resumes.
            fallback = threading.Timer(2, release.set)
            fallback.start()
            before = time.monotonic()
            download = asyncio.create_task(client.get("/v1/files/missing"))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                response = await client.get("/ping")
                elapsed = time.monotonic() - before
                assert response.status_code == 200
                assert elapsed < 1, "slow file database lookup blocked the event loop"
            finally:
                release.set()
                fallback.cancel()
                response = await download
            assert response.status_code == 404

    for name in ("_operations", "_writes", "_open_scope", "_room_folder"):
        monkeypatch.setattr(boundary, name, getattr(boundary, name, None), raising=False)
    boundary.bind_files(reads, boundary._writes, lambda *_: nullcontext(), boundary._room_folder)
    asyncio.run(check())
