"""Current provider contact and post handoffs until Agent runtimes move."""

from fastapi import HTTPException

from app.business.bot_posts import BotPostDelivery, BotPostRefused
from app.business.bot_tools import BotToolActor
from app.business.room_post_rules import InvalidMessageTarget
from app.infrastructure.postgres.conversations import _scope_state


class LegacyBotContact:
    def touch(self, bot: BotToolActor) -> None:
        from app.services.grokbot_agent import touch_contact

        touch_contact(_scope_state.get().store.db, bot)


class HostedBotPostRuntime:
    async def post(self, delivery: BotPostDelivery, *, reply: bool) -> None:
        from app.services.cloud_agent import _post_response

        bot, target = delivery.bot, delivery.target
        files = [{"fileId": file.id, "filename": file.filename,
                  "contentType": file.content_type or "application/octet-stream", "url": f"/v1/files/{file.id}"}
                 for file in delivery.files]
        try:
            await _post_response(
                _scope_state.get().store.db, bot.workspace_id, target.address, bot.agent_name, delivery.content,
                target.depth, attachments=files or None, explicit_targets=delivery.targets,
                dispatch_room_mentions=delivery.room_mentions, in_reply_to=target.message_id,
                trigger_source=target.asker or None,
                extra_metadata={"post_key": delivery.retry_key} if delivery.retry_key else None,
            )
        except (HTTPException, InvalidMessageTarget) as exc:
            if not reply:
                raise
            raise BotPostRefused(str(exc.detail) if isinstance(exc, HTTPException) else str(exc)) from exc
