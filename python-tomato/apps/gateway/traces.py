"""Records every chat request once, and hands the record on without ever waiting.

`TraceRequests` wraps the whole application, so it also sees refusals, crashes, clients that leave
and the real end of a stream. `TracePublisher` holds finished traces in a bounded buffer and moves
them to a Redis Stream in the background. If the buffer is full, new traces are dropped and counted.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from apps.gateway.cache import Lookup
from apps.gateway.directory import TeamContext
from apps.gateway.prompts import Exposure
from apps.gateway.providers.types import Completion
from apps.gateway.ratelimit import RateLimiter
from apps.gateway.routing import Attempt, Route
from shared.catalog import ModelSpec
from shared.config import GatewaySettings
from shared.traces import FIELD, AttemptTrace, Billing, Outcome, Repair, Reporter, TraceEvent

log = logging.getLogger(__name__)
TRACED = ("POST", "/v1/chat/completions")
CLIENT_CLOSED_REQUEST = 499
BATCH = 100
MAX_PAUSE_SECONDS = 5.0
SHUTDOWN_SECONDS = 3.0
# Anyone can send requests without a valid key. They must not push out real traces.
UNKNOWN_CALLERS_PER_SECOND = 5


def _agent(headers: Headers) -> tuple[uuid.UUID | None, int | None]:
    """Only a UUID and a small number are accepted, so no free text can get into a trace."""
    try:
        run = uuid.UUID(headers.get("x-tomato-agent-run", ""))
    except ValueError:
        return None, None
    step = headers.get("x-tomato-agent-step", "")
    return run, int(step) if step.isascii() and step.isdigit() and len(step) <= 3 else None


def _overall(states: list[Billing]) -> Billing:
    """The least finished state is the one worth knowing about."""
    order = (Billing.PENDING, Billing.RESERVED, Billing.SETTLED, Billing.RELEASED)
    return next((state for state in order if state in states), Billing.NONE)


class Trace:
    """What is known about one request so far. The request path fills in the public fields."""

    def __init__(self, headers: Headers) -> None:
        self.team: TeamContext | None = None
        self.streamed: bool | None = None
        self.shared_rate_limit: bool | None = None
        self.redactions: dict[str, int] = {}
        self.route: Route | None = None
        self.cache: Lookup | None = None
        self.model: ModelSpec | None = None
        self.prompt_version: str | None = None
        self.exposure: Exposure | None = None
        self.error_code: str | None = None
        self._finish_reason: str | None = None
        self._model_refusal = False
        self._agent = _agent(headers)
        self._started_at = datetime.now(UTC)
        self._started = time.perf_counter()
        self._status: int | None = None
        self._first_ms: int | None = None
        self._total_ms: int | None = None
        self._complete = False
        self._cancelled = False

    def _elapsed(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)

    def sending(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self._status = message["status"]
        elif message["type"] == "http.response.body":
            if self._first_ms is None and message.get("body"):
                self._first_ms = self._elapsed()
            if not message.get("more_body"):
                self._total_ms = self._elapsed()

    def completed(self) -> None:
        """The whole answer exists. A client that leaves now has missed nothing."""
        self._complete = True

    def answered(self, completion: Completion) -> None:
        """How the answer ended. Only its finish reason and whether it refused are kept."""
        reason = completion.finish_reason
        self._finish_reason = reason[:32] if reason and reason.isascii() else None
        self._model_refusal = completion.refusal is not None

    def client_left(self) -> None:
        if self._complete:
            return
        self._cancelled = True
        if self.route and self.route.attempts and self.route.attempts[-1].outcome == "ok":
            self.route.attempts[-1].outcome = "cancelled"

    def stream_failed(self, kind: str, code: str) -> None:
        self.error_code = code
        if self.route and self.route.attempts:
            self.route.attempts[-1].outcome = kind

    def crashed(self) -> None:
        self._status = self._status or 500
        self.error_code = "internal_error"

    def _outcome(self, status: int) -> Outcome:
        if self._cancelled or status == CLIENT_CLOSED_REQUEST:
            return Outcome.CANCELLED
        if 400 <= status < 500:
            return Outcome.REFUSED
        return Outcome.FAILED if self.error_code or status >= 500 else Outcome.OK

    def event(self, request_id: str, provider_mode: str) -> TraceEvent:
        if self._status is None:  # stopped before any answer, for example by a shutdown
            self._status, self._cancelled = CLIENT_CLOSED_REQUEST, True
        outcome = self._outcome(self._status)
        team, route, cache, model = self.team, self.route, self.cache, self.model
        run, step = self._agent
        attempts = [_attempt(attempt) for attempt in route.attempts] if route else []
        streaming = self.streamed and self._status == 200
        return TraceEvent(
            request_id=request_id,
            started_at=self._started_at,
            provider_mode=provider_mode,
            team_id=team and team.team_id,
            key_id=team and team.key_id,
            key_prefix=team and team.key_prefix,
            status=self._status,
            outcome=outcome,
            error_code=self.error_code,
            streamed=self.streamed,
            first_token_ms=self._first_ms if streaming else None,
            total_ms=self._elapsed() if self._total_ms is None else self._total_ms,
            requested_model=route and route.requested,
            strategy=route and route.strategy.value,
            chaos=route.chaos.value if route and route.chaos else None,
            provider=model and model.provider.value,
            model=model and model.id,
            prompt_version=self.prompt_version,
            fallback=route.used_fallback if route else False,
            repair=_repair(attempts, outcome),
            input_tokens=sum(a.input_tokens or 0 for a in attempts),
            output_tokens=sum(a.output_tokens or 0 for a in attempts),
            cost_inr=sum((a.cost_inr or Decimal(0) for a in attempts), Decimal(0)),
            billing=_overall([a.billing for a in attempts]),
            cache_result=cache and cache.result,
            cache_reason=(cache and cache.reason) or None,
            cache_similarity=cache and cache.similarity,
            shared_rate_limit=self.shared_rate_limit,
            redactions=self.redactions,
            agent_run_id=run,
            agent_step=step,
            decision=route.decision() if route else {},
            attempts=attempts,
            experiment_id=self.exposure and self.exposure.experiment_id,
            variant=self.exposure and self.exposure.variant,
            experiment_unit=self.exposure and self.exposure.unit,
            finish_reason=self._finish_reason,
            model_refusal=self._model_refusal,
        )


def _attempt(attempt: Attempt) -> AttemptTrace:
    usage = attempt.usage
    return AttemptTrace(
        provider=attempt.model.provider.value,
        model=attempt.model.id,
        outcome=attempt.outcome,
        status=attempt.status,
        duration_ms=attempt.duration_ms,
        input_tokens=usage and usage.prompt_tokens,
        output_tokens=usage and usage.completion_tokens,
        cost_inr=attempt.cost_inr,
        billing=Billing(attempt.hold.state) if attempt.hold else Billing.NONE,
    )


def _repair(attempts: list[AttemptTrace], outcome: Outcome) -> Repair:
    if not any(attempt.outcome == "invalid_output" for attempt in attempts):
        return Repair.NONE
    return Repair.SUCCEEDED if outcome is Outcome.OK else Repair.FAILED


class TracePublisher:
    def __init__(self, settings: GatewaySettings) -> None:
        self._stream = settings.trace_stream
        self._capacity = settings.trace_buffer_size
        self._stream_limit = settings.trace_stream_max_length
        self._timeout = settings.dependency_timeout_seconds
        self._interval = settings.heartbeat_interval_seconds
        self._queue: asyncio.Queue[TraceEvent] = asyncio.Queue(maxsize=self._capacity)
        self._batch: list[str] = []  # taken from the queue but not known to be in Redis
        self._transport = "ok"  # then unavailable or stream_full
        self._dropping = False
        self._limiter: RateLimiter | None = None
        self._second = 0
        self._unknown_callers = 0
        self.reporter = Reporter(self._stream, "gateway", self.state)

    def state(self) -> dict[str, Any]:
        """Two different outages: traces not leaving, and request counts not being shared."""
        limiter = self._limiter
        return {
            "buffered": self._queue.qsize() + len(self._batch),
            "buffer_size": self._capacity,
            "transport": self._transport,
            "rate_limit_store": "ok" if limiter is None or limiter.shared else "unavailable",
        }

    def offer(self, event: TraceEvent) -> None:
        if event.team_id is None and event.status == 401 and not self._admit_unknown_caller():
            self.reporter.add(unknown_callers_skipped=1)
            return
        try:
            self._queue.put_nowait(event)
            self._dropping = False
        except asyncio.QueueFull:
            self.reporter.add(dropped=1)
            if not self._dropping:  # once, not for every request
                log.warning("trace_buffer_full")
            self._dropping = True

    def _admit_unknown_caller(self) -> bool:
        second = int(time.monotonic())
        if second != self._second:
            self._second, self._unknown_callers = second, 0
        self._unknown_callers += 1
        return self._unknown_callers <= UNKNOWN_CALLERS_PER_SECOND

    async def run_forever(self, redis: Redis, limiter: RateLimiter) -> None:
        self._limiter = limiter
        reports = asyncio.create_task(self.reporter.run_forever(redis, self._interval))
        try:
            pause = 0.0
            while True:
                if not self._batch:
                    self._batch.append((await self._queue.get()).model_dump_json())
                    self._fill_batch()  # not during retries, so memory use has a firm limit
                if await self._publish(redis):
                    pause = 0.0
                    continue
                self.reporter.add(publish_retries=1)
                pause = min(MAX_PAUSE_SECONDS, pause * 2 or 0.25)
                await asyncio.sleep(pause)
        finally:
            reports.cancel()
            await asyncio.gather(reports, return_exceptions=True)

    def _fill_batch(self) -> None:
        while len(self._batch) < BATCH and not self._queue.empty():
            self._batch.append(self._queue.get_nowait().model_dump_json())

    async def _publish(self, redis: Redis) -> bool:
        """If the reply is lost, the batch is sent again. The worker stores each request once."""
        problem = None
        try:
            async with asyncio.timeout(self._timeout):
                # Waiting here, instead of letting Redis trim, means every loss is counted.
                if await redis.xlen(self._stream) >= self._stream_limit:
                    problem = "stream_full"
                else:
                    async with redis.pipeline(transaction=True) as pipe:
                        for event in self._batch:
                            pipe.xadd(self._stream, {FIELD: event})
                        await pipe.execute()
        except Exception as error:  # nothing may end this task, or traces would stop for good
            problem = "unavailable"
            if self._transport != problem:
                log.warning("trace_transport_unavailable", exc_info=error)
        if problem:
            if problem == "stream_full" and self._transport != problem:
                log.warning("trace_stream_full")
            self._transport = problem
            return False
        if self._transport != "ok":
            log.info("trace_transport_recovered")
        self._transport = "ok"
        self.reporter.add(published=len(self._batch))
        self._batch.clear()
        return True

    async def sent(self) -> None:
        """Waits until `run_forever` has sent everything offered so far, for a limited time."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._timeout):
                # The queue has no "empty" event, and this is short.
                while self._queue.qsize() or self._batch:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

    async def drain(self, redis: Redis) -> None:
        """On shutdown: one last try to send what is left, for a limited time."""
        try:
            async with asyncio.timeout(SHUTDOWN_SECONDS):
                self._fill_batch()
                while self._batch and await self._publish(redis):
                    self._fill_batch()
                if lost := self._queue.qsize() + len(self._batch):
                    self.reporter.add(dropped=lost)
                await self.reporter.leave(redis, self._interval)
        except (RedisError, OSError):
            pass
        if lost := self._queue.qsize() + len(self._batch):
            log.warning("traces_lost_on_shutdown count=%s", lost)


class TraceRequests:
    """Plain ASGI, like IdentifyResponses, so that disconnects and streams are not disturbed."""

    def __init__(self, app: ASGIApp, publisher: TracePublisher, provider_mode: str) -> None:
        self._app = app
        self._publisher = publisher
        self._mode = provider_mode

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (scope["method"], scope["path"]) != TRACED:
            await self._app(scope, receive, send)
            return
        trace = Trace(Headers(scope=scope))
        state = scope.setdefault("state", {})
        state["trace"] = trace

        async def observed(message: Message) -> None:
            trace.sending(message)
            await send(message)

        try:
            await self._app(scope, receive, observed)
        except Exception:
            trace.crashed()
            raise
        finally:
            trace.error_code = trace.error_code or state.get("error_code")
            try:
                self._publisher.offer(trace.event(state["request_id"], self._mode))
            except Exception:  # a fault in tracing must never become a fault in the answer
                log.error("trace_not_recorded", exc_info=True)
