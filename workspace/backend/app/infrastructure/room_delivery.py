"""Start hosted agents. Committed event inserts already wake polling agents."""

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy import select

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.database import SessionLocal
from app.models import CloudAgentConfig
from app.services.event_delivery import event_payload


def _has_hosted_target(workspace_id, agents):
    with SessionLocal() as db:
        return db.scalar(select(CloudAgentConfig.agent_name).where(
            CloudAgentConfig.workspace_id == workspace_id,
            CloudAgentConfig.status == "active",
            CloudAgentConfig.agent_name.in_(agents),
        ).limit(1)) is not None


class RoomDelivery:
    def __init__(self, invoke: Callable[[str, dict], Awaitable[None]]):
        self.invoke = invoke

    async def deliver(self, item: Message) -> None:
        agents = [name for name in (item.metadata or {}).get("target_agents", ()) if name != NO_RESPONSE]
        if agents and await asyncio.to_thread(_has_hosted_target, item.network_id, agents):
            await self.invoke(item.network_id, event_payload(item))


class AssistantNoteDelivery:
    def __init__(self, invoke: Callable[[str, dict], Awaitable[None]]):
        self.invoke = invoke

    async def deliver(self, item: Message) -> None:
        await self.invoke(item.network_id, event_payload(item))
