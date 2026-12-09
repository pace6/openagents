"""Provider selection, transport and normalization for the Room recipient model."""

import asyncio
import logging
import re

from app.business.room_recipient_selection import Assign, RoutingClient, RoutingDisposition, RoutingQuestion
from app.config import config
from app.services import message_router, router_health, router_model


logger = logging.getLogger("app.services.room_routing")


_DECISION_INSTRUCTIONS = (
    "Who should respond to the LATEST human message? Pick the agent the message asks to act, "
    "or the agent whose task it continues (a follow-up, an answer to that agent's question, a revision). "
    "An agent only referred to as a source is not the recipient."
)


async def off_loop(role, call):
    """Time the synchronous provider call on a worker thread."""
    return await asyncio.to_thread(router_health.timed, role, call)


def _decide_recipient(question: RoutingQuestion) -> str:
    state = "\n".join(filter(None, [
        "Team chat room. Agents in the room:", *(line for _, line in question.participants),
        f"Human participants (NOT agents): {question.people}", question.plan,
        "Conversation evidence (chronological):", str(question.history), "",
        f"LATEST message from HUMAN {question.sender}:", question.content,
    ]))
    criteria = {name: line.strip().removeprefix("- ") for name, line in question.participants}
    criteria["stop"] = ("No agent should respond: the message is for a human, an acknowledgement, "
                        "small talk, or a cancellation.")
    criteria["ask"] = "The person wants agent help but which agent is unclear."
    choice = message_router.decide(config.MESSAGE_ROUTER_BASE_URL, config.MESSAGE_ROUTER_API_KEY,
                                   config.MESSAGE_ROUTER_MODEL, state, criteria, _DECISION_INSTRUCTIONS)
    return choice if choice in ("stop", "ask") else f"next:{choice}"


def _classify(question: RoutingQuestion, client, provider, model, max_tokens):
    if provider == "openai":
        response = client.chat.completions.create(
            model=model, max_tokens=max_tokens,
            **({"extra_body": {"thinking": {"type": "disabled"}}}
               if model.lower().startswith("deepseek") else {}),
            **({"temperature": 0} if question.human_stop else {}),
            messages=[{"role": "user", "content": question.prompt}],
        )
        return (response.choices[0].message.content or "").strip()
    response = client.messages.create(
        model=model, max_tokens=max_tokens,
        **({"temperature": 0} if question.human_stop else {}),
        messages=[{"role": "user", "content": question.prompt}],
    )
    return router_model.anthropic_text(response).strip()


def _validate_dedicated(raw: str, question: RoutingQuestion, error: str) -> None:
    candidates = {f"next:{name.lower()}" for name, _ in question.participants}
    if raw.lower() not in {"stop", "ask"} | candidates:
        raise ValueError(error)


class RoomRecipientProvider:
    def client(self, *, human_stop: bool) -> RoutingClient | None:
        dedicated = human_stop and bool(config.MESSAGE_ROUTER_MODEL)
        if not ((dedicated and config.MESSAGE_ROUTER_API_KEY) or router_model.get_router_api_key()):
            return None
        return RoutingClient.DEDICATED if dedicated else RoutingClient.GENERAL

    async def _dedicated(self, question: RoutingQuestion) -> tuple[str, str]:
        try:
            if message_router.uses_decisions():
                provider = "decisions"
                raw = await off_loop("message", lambda: _decide_recipient(question))
            else:
                client = message_router.get_client(config.MESSAGE_ROUTER_BASE_URL, config.MESSAGE_ROUTER_API_KEY)
                provider = "openai"
                model = config.MESSAGE_ROUTER_MODEL
                raw = await off_loop("message", lambda: _classify(question, client, provider, model, 500))
            _validate_dedicated(raw, question, "Classifier returned an invalid routing decision")
        except Exception as primary_error:
            logger.warning("Dedicated classifier failed (%s); trying ROUTER_LLM backup", type(primary_error).__name__)
            if not router_model.get_router_api_key():
                raise RuntimeError("Router backup has no configured API key") from primary_error
            client, provider = router_model.get_llm_client()
            model = router_model.get_router_model()
            client = client.with_options(timeout=15, max_retries=0)
            raw = await off_loop("general", lambda: _classify(question, client, provider, model, 256))
            _validate_dedicated(raw, question, "Router backup returned an invalid routing decision")
        return raw, provider

    async def decide(self, client: RoutingClient, question: RoutingQuestion):
        try:
            if client is RoutingClient.DEDICATED:
                raw, provider = await self._dedicated(question)
            else:
                sdk, provider = router_model.get_llm_client()
                model = router_model.get_router_model()
                raw = await off_loop("general", lambda: _classify(question, sdk, provider, model, 256))
            result = raw.lower()
            logger.info("LLM router decision: %s (channel=%s, sender=%s, provider=%s)",
                        raw, question.room, question.sender, provider)
            if result == "stop":
                return RoutingDisposition.STOP
            if result == "ask":
                return RoutingDisposition.ASK
            if question.human_stop and not re.fullmatch(r"next:[\w-]+", result):
                return RoutingDisposition.UNSELECTED
            if result.startswith("next:"):
                return Assign(raw[len("next:"):].strip().split(",")[0].strip())
            return RoutingDisposition.UNSELECTED
        except Exception as error:
            logger.error("LLM router failed (%s): %s", "no response" if question.human_stop else "legacy fallback", error)
            return RoutingDisposition.UNAVAILABLE
