"""Prepare routine instructions with the configured context provider."""

import asyncio
import logging
from typing import Optional

from app.business.routines import fallback_context


logger = logging.getLogger(__name__)

MAX_CONVERSATION_CHARS = 8000

def generate_routine_context(
    name: str, message: str, schedule_desc: str,
    conversation_history: Optional[str] = None,
) -> str:
    """Call the LLM to expand a brief task description into comprehensive routine context."""
    from app.services.router_model import (
        anthropic_text,
        get_llm_client,
        get_router_api_key,
        get_router_model,
    )

    fallback = fallback_context(name, message, schedule_desc)

    if not get_router_api_key():
        logger.warning("No LLM API key for routine context generation, using fallback")
        return fallback

    conversation_block = ""
    if conversation_history:
        truncated = conversation_history[:MAX_CONVERSATION_CHARS]
        conversation_block = (
            "\n\nRecent conversation history (use this to understand the full context "
            "behind the task — what was discussed, any specific details, URLs, tools, "
            "or preferences mentioned):\n"
            "---\n"
            f"{truncated}\n"
            "---\n"
        )

    prompt = (
        "You are helping set up a recurring automated task for an AI agent in a workspace. "
        "Based on the task description and conversation context below, write comprehensive "
        "instructions that the agent will receive each time this routine fires. The instructions "
        "should be clear, specific, and actionable. Incorporate relevant details from the "
        "conversation history if available.\n\n"
        f"Task name: {name}\n"
        f"Task description: {message}\n"
        f"Schedule: {schedule_desc}"
        f"{conversation_block}\n"
        "Write the routine context (2-4 paragraphs). Be specific about what the agent should do, "
        "what to check, and what format to use for any output. "
        "Do not include any preamble — just the context instructions."
    )

    try:
        client, provider = get_llm_client()
        model = get_router_model()

        if provider == "openai":
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1024,
            )
            return resp.choices[0].message.content.strip()
        else:
            resp = client.messages.create(
                model=model,
                max_tokens=1024,
                messages=[{"role": "user", "content": prompt}],
            )
            return anthropic_text(resp).strip()
    except Exception as exc:
        logger.warning("LLM context generation failed (%s), using fallback", exc)
        return fallback

class RoutineContextPreparation:
    async def prepare(self, name: str, message: str, schedule: str, history: str | None) -> str:
        return await asyncio.to_thread(generate_routine_context, name, message, schedule, history)
