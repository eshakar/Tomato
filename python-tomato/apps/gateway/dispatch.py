"""Tries a route's models until one starts answering.

After a failure the next untried model is called at once, preferring another provider. Only when
every model has failed does a retry wait, with growing random delays. Nothing has been sent to the
client yet at this point, so trying again can never repeat text or tool calls.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.health import Permit, ProviderHealth
from apps.gateway.metering import Hold, Meter, MeteredStream
from apps.gateway.providers.types import (
    Completion,
    Delta,
    FailureKind,
    Provider,
    ProviderCall,
    ProviderError,
)
from apps.gateway.routing import Attempt, Route
from shared.billing import OverLimitError
from shared.catalog import ModelSpec
from shared.config import GatewaySettings
from shared.providers import ProviderName

log = logging.getLogger(__name__)
# These may pass by themselves, so they count towards the breaker and may be retried.
TRANSIENT = {
    FailureKind.RATE_LIMITED,
    FailureKind.UNAVAILABLE,
    FailureKind.TIMEOUT,
    FailureKind.CONNECTION,
    FailureKind.INVALID_RESPONSE,
}
MAX_BACKOFF_SECONDS = 4.0


@dataclass(frozen=True)
class Answer:
    model: ModelSpec
    dropped: list[str]
    completion: Completion | None = None
    # For streams: the first piece of output, already received, and the rest.
    first: Delta | None = None
    rest: MeteredStream | None = None


@dataclass
class _Candidate:
    model: ModelSpec
    failures: int = 0
    ready_at: float = 0.0


class Dispatcher:
    def __init__(
        self,
        providers: dict[ProviderName, Provider],
        health: ProviderHealth,
        settings: GatewaySettings,
        meter: Meter,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._providers = providers
        self._health = health
        self._meter = meter
        self._max_attempts = settings.provider_max_attempts
        self._base_delay = settings.retry_base_seconds
        self._max_retry_after = settings.retry_after_max_seconds
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter

    async def run(self, route: Route, chat: SafeChatRequest, deadline: float) -> Answer:
        waiting = [_Candidate(model) for model in route.ranked]
        failures: list[ProviderError] = []
        waits: list[float] = []  # known times until a model is worth calling again
        refused: OverLimitError | None = None
        calls = 0
        while waiting and calls < self._max_attempts:
            candidate = self._next(waiting, failures)
            pause = candidate.ready_at - self._clock()
            if self._clock() + max(pause, 0) >= deadline:
                break
            if pause > 0:
                await self._sleep(pause)
            permit = await self._health.acquire(candidate.model)
            if not permit.allowed:
                waiting.remove(candidate)
                route.skipped_open.append(candidate.model.id)
                waits.append(permit.retry_after or 0)
                continue
            try:
                hold = await self._meter.hold(candidate.model, chat)
            except OverLimitError as error:
                # A cheaper model may still fit in what is left.
                await self._health.released(candidate.model, permit)
                waiting.remove(candidate)
                route.over_limit.append(candidate.model.id)
                refused = refused or error
                continue
            except BaseException:
                await self._health.released(candidate.model, permit)
                raise
            calls += 1
            try:
                return await self._attempt(route, candidate.model, permit, chat, hold)
            except ProviderError as error:
                if error.kind is FailureKind.REJECTED:
                    raise  # the request itself is at fault, so no other model is tried
                failures.append(error)
                candidate.failures += 1
                if error.retry_after is not None:
                    waits.append(error.retry_after)
                delay = self._delay(candidate.failures, error)
                if error.kind not in TRANSIENT or delay is None:
                    waiting.remove(candidate)
                else:
                    candidate.ready_at = self._clock() + delay
        if refused:
            raise self._meter.refusal(refused)
        raise _exhausted(failures, waits)

    def _next(self, waiting: list[_Candidate], failures: list[ProviderError]) -> _Candidate:
        fresh = [c for c in waiting if not c.failures]
        if not fresh:
            return min(waiting, key=lambda c: c.ready_at)
        troubled = {error.provider for error in failures}
        return min(fresh, key=lambda c: c.model.provider in troubled)  # keeps rank order

    def _delay(self, failures: int, error: ProviderError) -> float | None:
        """Seconds until this model may be retried, or None if it asked for too long a wait."""
        if (error.retry_after or 0) > self._max_retry_after:
            return None
        ceiling = min(MAX_BACKOFF_SECONDS, self._base_delay * 2 ** (failures - 1))
        return max(ceiling * (0.5 + self._jitter() / 2), error.retry_after or 0)

    async def _attempt(
        self, route: Route, model: ModelSpec, permit: Permit, chat: SafeChatRequest, hold: Hold
    ) -> Answer:
        attempt = Attempt(model)
        route.attempts.append(attempt)
        started = self._clock()
        payload, dropped = chat.payload_for(model)
        call = ProviderCall(model, payload)
        provider = self._providers[model.provider]
        stream: MeteredStream | None = None
        try:
            if chat.stream:
                stream = MeteredStream(provider.stream(call), hold)
                first = await anext(stream, None)
                attempt.duration_ms = round((self._clock() - started) * 1000)
                if first is None:
                    raise ProviderError(model.provider, FailureKind.INVALID_RESPONSE)
                answer = Answer(model, dropped, first=first, rest=stream)
                await self._health.record_first_token(model, attempt.duration_ms)
            else:
                completion = await provider.complete(call)
                attempt.duration_ms = round((self._clock() - started) * 1000)
                await hold.settle(completion.usage, otherwise="not_reported")
                attempt.usage, attempt.cost_inr = completion.usage, hold.cost_inr
                answer = Answer(model, dropped, completion=completion)
            await self._health.succeeded(model, permit)
            attempt.outcome = "ok"
            return answer
        except ProviderError as error:
            attempt.outcome, attempt.status = error.kind.value, error.status
            await hold.failed(error)
            if stream:
                await _close_quietly(stream)
            log.warning(
                "provider_failed provider=%s model=%s kind=%s status=%s code=%s",
                model.provider.value,
                model.id,
                error.kind.value,
                error.status,
                error.upstream_code,
            )
            if error.kind in TRANSIENT:
                await self._health.failed(model, permit)
            else:
                await self._health.released(model, permit)
            raise
        except BaseException:  # the client left, or the request ran out of time
            attempt.outcome = "cancelled"
            await hold.settle(None, otherwise="cancelled")
            if stream:
                await _close_quietly(stream)
            await self._health.released(model, permit)
            raise
        finally:
            if attempt.duration_ms is None:
                attempt.duration_ms = round((self._clock() - started) * 1000)


async def _close_quietly(stream: MeteredStream) -> None:
    with suppress(ProviderError):
        await stream.aclose()


def _exhausted(failures: list[ProviderError], waits: list[float]) -> GatewayError:
    if failures and all(error.kind not in TRANSIENT for error in failures) and not waits:
        return GatewayError(
            502,
            "provider_misconfigured",
            "The gateway's access to its model providers is not set up correctly.",
            type_="server_error",
        )
    headers = {"Retry-After": str(max(1, round(min(waits))))} if waits else None
    return GatewayError(
        503,
        "all_providers_unavailable",
        "No model this team may use is available right now. Try again shortly.",
        type_="server_error",
        headers=headers,
    )
