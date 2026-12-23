"""The call that starts a run of Hermes, Pixel Bot or Erawan OPS."""

import httpx

from app.infrastructure.agent_runtimes.bot_call import Callee, RetryRule, call_with_retry


async def start_run(http: httpx.AsyncClient, root: str, headers: dict, body: dict, callee: Callee,
                    rule: RetryRule) -> httpx.Response:
    """The far side's answer once it took the run. Every try sends the same headers, Idempotency-Key included,
    so the far side can tell a repeat."""

    async def attempt() -> httpx.Response:
        response = await http.post(f"{root}/runs", headers=headers, json=body)
        response.raise_for_status()
        return response

    return await call_with_retry(attempt, callee, rule)
