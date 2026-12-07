"""Publish committed Watch wakes and hand them to the hosted runtime."""

import asyncio
import json
from dataclasses import asdict

from app import cache
from app.business.watches import SavedWake
from app.services.event_delivery import invalidate_poll_cache


class WatchWakeDelivery:
    def __init__(self, invoke_hosted):
        self.invoke_hosted = invoke_hosted
        self._tasks: set[asyncio.Task] = set()

    def publish(self, workspace: str, wake: SavedWake) -> None:
        try:
            invalidate_poll_cache(workspace, wake.type)
        except Exception:
            pass
        try:
            cache.publish_event(f"ws:{workspace}:events",
                                json.dumps(asdict(wake), default=str, separators=(",", ":")).encode())
        except Exception:
            pass

    async def dispatch(self, workspace: str, wake: SavedWake, *, wait: bool) -> None:
        invocation = self.invoke_hosted(workspace, asdict(wake))
        if wait:
            await invocation
        else:
            task = asyncio.get_running_loop().create_task(invocation)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
