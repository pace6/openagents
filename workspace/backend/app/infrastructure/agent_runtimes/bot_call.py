"""The retry that every outside call uses: a call that hands a message to a bot, or a prompt to an AI model.

A bot may act on a message as soon as it has it. So a call is made again only when the other side cannot have
taken it: no connection was made, or it answered with a status that means "not now".
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Seconds to wait for a connection, in every outside call.
CONNECT_LIMIT = 10.0
TOO_MANY_REQUESTS = 429
NOT_AVAILABLE = 503


@dataclass(frozen=True)
class Callee:
    """Whom an outside call reaches, for the log. `bot` is None when no bot makes the call."""
    bot: str | None
    provider: str
    model: str | None


@dataclass(frozen=True)
class RetryRule:
    """How often a call is made again, the waits between (compute_wait), and the statuses that allow it."""
    retries: int
    base: float
    cap: float
    jitter: float
    statuses: frozenset[int]


BOT_RULE = RetryRule(retries=3, base=1.0, cap=8.0, jitter=0.25, statuses=frozenset({NOT_AVAILABLE}))
RATE_LIMITED_RULE = RetryRule(retries=3, base=1.0, cap=8.0, jitter=0.25,
                              statuses=frozenset({TOO_MANY_REQUESTS, NOT_AVAILABLE}))
# A setup test: the person who presses it sees the result at once.
ONE_TRY = RetryRule(retries=0, base=0.0, cap=0.0, jitter=0.0, statuses=frozenset())


@dataclass(frozen=True)
class Answered(Generic[T]):
    value: T


@dataclass(frozen=True)
class Refused:
    """The other side answered with an error status."""
    error: httpx.HTTPStatusError


@dataclass(frozen=True)
class NotSent:
    """No connection was made."""
    error: httpx.TransportError


@dataclass(frozen=True)
class TimedOut:
    """The request was sent and no answer came in time: the other side may be working on it."""
    error: httpx.ReadTimeout


@dataclass(frozen=True)
class Unclear:
    """The call broke off without telling whether the request was sent."""
    error: httpx.HTTPError


TryResult = Answered[T] | Refused | NotSent | TimedOut | Unclear


class AgentRunError(RuntimeError):
    """A refusal or failure worded for the people in the room, who are shown it as it is."""


class AnswerTimedOut(Exception):
    """The other side was sent the request and did not answer it in time."""


async def call_with_retry(attempt: Callable[[], Awaitable[T]], callee: Callee, rule: RetryRule) -> T:
    """What `attempt` returns, made again under `rule`. Raises AnswerTimedOut when the answer timed out, and
    the error of the last try otherwise."""
    tries_made = 1
    result = await try_once(attempt)
    warn_rate_limit(result, callee, tries_made)
    while (wait := choose_wait(result, tries_made, rule)) is not None:
        await asyncio.sleep(wait)
        tries_made += 1
        result = await try_once(attempt)
        warn_rate_limit(result, callee, tries_made)
    return take_answer(result)


async def try_once(attempt: Callable[[], Awaitable[T]]) -> TryResult[T]:
    """How one try ended. An error that is not from httpx passes through."""
    try:
        return Answered(await attempt())
    except httpx.HTTPStatusError as exc:
        return Refused(exc)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        return NotSent(exc)
    except httpx.ReadTimeout as exc:
        return TimedOut(exc)
    except httpx.HTTPError as exc:
        return Unclear(exc)


def choose_wait(result: TryResult[T], tries_made: int, rule: RetryRule) -> float | None:
    """Seconds to wait before the call is made again; None when it is not."""
    if tries_made > rule.retries:
        return None
    match result:
        case NotSent():
            return compute_wait(tries_made - 1, rule)
        case Refused(error) if error.response.status_code in rule.statuses:
            return compute_wait(tries_made - 1, rule)
        case _:
            return None


def compute_wait(retry: int, rule: RetryRule) -> float:
    """Exponential backoff before retry 0, 1, 2 and so on. The random part keeps several bots that one message
    calls from trying the same service again at the same moment."""
    return min(rule.cap, rule.base * 2 ** retry) * random.uniform(1, 1 + rule.jitter)


def warn_rate_limit(result: TryResult[T], callee: Callee, tries_made: int) -> None:
    """Logs each 429, also when a later try succeeds, so that how often they come can be looked into."""
    if isinstance(result, Refused) and result.error.response.status_code == TOO_MANY_REQUESTS:
        logger.warning("bot_call: HTTP 429 for bot %s from %s, model %s, on try %d",
                       callee.bot or "-", callee.provider, callee.model or "-", tries_made)


def take_answer(result: TryResult[T]) -> T:
    match result:
        case Answered(value):
            return value
        case TimedOut(error):
            raise AnswerTimedOut from error
        case Refused(error) | NotSent(error) | Unclear(error):
            raise error
