"""Current provider contact and post handoffs until Agent runtimes move."""

from fastapi import HTTPException

from app.business.bot_posts import BotPostDelivery, BotPostRefused, DirectOutcome
from app.business.bot_tools import BotToolActor
from app.business.room_post_rules import InvalidMessageTarget
from app.infrastructure.postgres.conversations import _scope_state


class LegacyBotContact:
    def touch(self, bot: BotToolActor) -> None:
        from app.services.grokbot_agent import touch_contact

        touch_contact(_scope_state.get().store.db, bot)


class HostedBotPostRuntime:
    async def post(self, delivery: BotPostDelivery, *, reply: bool) -> DirectOutcome | None:
        from app.services.cloud_agent import _post_response

        bot, target = delivery.bot, delivery.target
        files = [{"fileId": file.id, "filename": file.filename,
                  "contentType": file.content_type or "application/octet-stream", "url": f"/v1/files/{file.id}"}
                 for file in delivery.files]
        starts_direct = not reply and not target.address.startswith("channel/")
        try:
            posted = await _post_response(
                _scope_state.get().store.db, bot.workspace_id, target.address, bot.agent_name, delivery.content,
                target.depth, attachments=files or None, explicit_targets=delivery.targets,
                dispatch_room_mentions=delivery.room_mentions, in_reply_to=target.message_id,
                trigger_source=target.asker or None,
                starts_direct=starts_direct,
                extra_metadata={"post_key": delivery.retry_key} if delivery.retry_key else None,
            )
        except (HTTPException, InvalidMessageTarget) as exc:
            if not reply:
                raise
            raise BotPostRefused(str(exc.detail) if isinstance(exc, HTTPException) else str(exc)) from exc
        return self._outcome(bot, posted) if starts_direct else None

    @staticmethod
    def _outcome(bot: BotToolActor, posted: dict | None) -> DirectOutcome:
        from app.business.hosted_runs import hosted_targets
        from app.infrastructure.postgres.bot_tools import held_message_ids
        from app.infrastructure.postgres.direct_messages import runs_here
        from app.services.cloud_agent import _hosted_limits

        if posted is None:
            return DirectOutcome.NOT_POSTED
        target, metadata = posted["target"], posted["metadata"]
        if not target.startswith("openagents:"):
            return DirectOutcome.DELIVERED
        if metadata.get("loop_guard"):
            return DirectOutcome.QUIETED
        db, name = _scope_state.get().store.db, target.removeprefix("openagents:")
        if posted["id"] in held_message_ids(db, bot.workspace_id, posted["source"], target):
            return DirectOutcome.HELD
        if runs_here(db, bot.workspace_id, name) and not hosted_targets(
                metadata.get("target_agents"), metadata["cloud_agent_depth"], None, _hosted_limits()):
            return DirectOutcome.RUN_LIMIT
        return DirectOutcome.DELIVERED
