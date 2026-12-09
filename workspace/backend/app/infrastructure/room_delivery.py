"""Start hosted agents. Committed event inserts already wake polling agents."""

import asyncio
from collections.abc import Awaitable, Callable

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.business.hosted_runs import HostedConfigs
from app.database import SessionLocal
from app.infrastructure.postgres.conversations import open_read_scope
from app.services.event_delivery import event_payload


class RoomDelivery:
    def __init__(self, invoke: Callable[[str, dict], Awaitable[None]], configs: HostedConfigs):
        self.invoke = invoke
        self.configs = configs

    def _has_hosted_target(self, workspace_id, agents):
        with SessionLocal() as db, open_read_scope(db, workspace_id):
            return bool(self.configs.active(agents))

    async def deliver(self, item: Message) -> None:
        agents = [name for name in (item.metadata or {}).get("target_agents", ()) if name != NO_RESPONSE]
        if agents and await asyncio.to_thread(self._has_hosted_target, item.network_id, agents):
            await self.invoke(item.network_id, event_payload(item))


class AssistantNoteDelivery:
    def __init__(self, invoke: Callable[[str, dict], Awaitable[None]]):
        self.invoke = invoke

    async def deliver(self, item: Message) -> None:
        await self.invoke(item.network_id, event_payload(item))
