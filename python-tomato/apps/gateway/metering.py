"""Reserves money before each provider call and settles it afterwards, whatever happens between.

Closing a hold runs in its own task. A client that leaves, or a request that runs out of time,
cancels the request but not the bookkeeping.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any, Protocol
from weakref import WeakValueDictionary

from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError

from apps.gateway.directory import TeamContext
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.providers.types import Delta, ProviderError, Usage
from shared.alert_marks import mark_refused
from shared.billing import (
    EVALUATOR_POOL,
    Limit,
    OverLimitError,
    Period,
    Reservation,
    State,
    TokenUsage,
)
from shared.catalog import Catalog, ModelSpec, Rates
from shared.config import GatewaySettings
from shared.teams import TeamKind

log = logging.getLogger(__name__)
RETRY_SECONDS = (0.2, 1.0, 5.0)
GRACE_SECONDS = 60  # after a request must have ended, before calling its hold abandoned
SHUTDOWN_SECONDS = 8


class LedgerStore(Protocol):
    @property
    def clock(self) -> Callable[[], datetime]: ...

    def period(self) -> Period: ...
    async def reserve(self, wanted: Reservation) -> None: ...
    async def settle(
        self, attempt_id: uuid.UUID, rates: Rates, usage: TokenUsage
    ) -> Decimal | None: ...
    async def release(self, attempt_id: uuid.UUID, reason: str) -> bool: ...
    async def mark_pending(self, attempt_id: uuid.UUID, reason: str) -> bool: ...
    async def reconcile(self) -> dict[str, int]: ...


class Billing:
    """One per gateway process."""

    def __init__(
        self,
        ledger: LedgerStore,
        catalog: Catalog,
        settings: GatewaySettings,
        marks: Redis | None = None,
    ) -> None:
        self.ledger = ledger
        # Where a budget refusal is marked for the spend alerts (shared/alert_marks.py).
        self.marks = marks
        self.catalog = catalog
        self.lifetime = timedelta(seconds=settings.request_deadline_seconds + GRACE_SECONDS)
        self.timeout = settings.dependency_timeout_seconds
        self._interval = settings.billing_reconcile_seconds
        self._tasks: set[asyncio.Task[Any]] = set()
        # Calls for one account wait for the same database row, each on a connection of its own.
        # With a third of the connections at most, a stuck row cannot stop the other teams.
        self._lane_width = max(1, settings.database_connections // 3)
        self._lanes: WeakValueDictionary[uuid.UUID, asyncio.Semaphore] = WeakValueDictionary()

    def lane(self, team: TeamContext) -> asyncio.Semaphore:
        account = EVALUATOR_POOL if team.team_kind is TeamKind.EVALUATOR else team.team_id
        lane = self._lanes.get(account)
        if lane is None:
            self._lanes[account] = lane = asyncio.Semaphore(self._lane_width)
        return lane

    def meter(self, team: TeamContext, request_id: str) -> "Meter":
        return Meter(self, team, request_id)

    def start[T](self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def close_hold[T](
        self, attempt_id: uuid.UUID, lane: asyncio.Semaphore, close: Callable[[], Awaitable[T]]
    ) -> T | None:
        """Retries for a while. If it still fails, reconciliation charges the full reservation."""
        for pause in (*RETRY_SECONDS, None):
            try:
                async with asyncio.timeout(self.timeout), lane:
                    return await close()
            except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
                if pause is None:
                    log.error("hold_not_closed attempt=%s", attempt_id, exc_info=True)
                    return None
            await asyncio.sleep(pause)
        return None

    async def reconcile_forever(self) -> None:
        while True:
            try:
                done = await self.ledger.reconcile()
                if any(done.values()):
                    log.warning("reconciled pending=%s estimated=%s", *done.values())
            except Exception:
                log.warning("reconcile_failed", exc_info=True)
            await asyncio.sleep(self._interval)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=SHUTDOWN_SECONDS)


class Meter:
    """One per request. Every provider call it allows is a separate attempt."""

    def __init__(self, billing: Billing, team: TeamContext, request_id: str) -> None:
        self._billing = billing
        self._team = team
        self._request_id = request_id
        self._lane = billing.lane(team)
        self._attempts = 0

    async def hold(self, model: ModelSpec, chat: SafeChatRequest) -> "Hold":
        """Raises OverLimitError if the team cannot afford the worst case."""
        billing = self._billing
        now = billing.ledger.clock()
        self._attempts += 1
        wanted = Reservation(
            id=uuid.uuid4(),
            team_id=self._team.team_id,
            key_id=self._team.key_id,
            request_id=self._request_id,
            attempt=self._attempts,
            provider=model.provider.value,
            model=model.id,
            input_tokens=min(chat.most_input_tokens, model.input_limit),
            output_tokens=chat.output_allowance(model),
            rates=billing.catalog.rates(model, now.date()),
            review_at=now + billing.lifetime,
        )

        async def reserve() -> None:
            async with asyncio.timeout(billing.timeout), self._lane:
                await billing.ledger.reserve(wanted)

        hold = Hold(billing, wanted.id, wanted.rates, self._lane)
        task = billing.start(reserve())
        try:
            await asyncio.shield(task)
        except OverLimitError:
            raise
        except (SQLAlchemyError, OSError):
            log.warning("reservation_failed", exc_info=True)
            hold.abandon(task)  # the commit may have succeeded before the reply was lost
            raise GatewayError(
                503,
                "service_unavailable",
                "The gateway can't check this team's budget right now. Try again shortly.",
                type_="server_error",
                headers={"Retry-After": "1"},
            ) from None
        except asyncio.CancelledError:
            hold.abandon(task)
            raise
        return hold

    def refusal(self, error: OverLimitError) -> GatewayError:
        """A 429 that says which limit, and does not invite the SDK to retry."""
        period = self._billing.ledger.period()
        headers = {"x-should-retry": "false"}
        if error.cap > 0:  # waiting does not help a team whose limit is zero
            left = period.resets_at - self._billing.ledger.clock()
            headers["Retry-After"] = str(max(1, int(left.total_seconds()) + 1))
        if error.limit is Limit.TOKENS:
            code = "token_cap_exceeded"
            message = (
                f"This team has {error.left:,} tokens left this month, and this request could "
                f"use up to {error.needed:,}. A lower max_tokens needs less."
            )
        elif error.limit is Limit.BUDGET:
            if (marks := self._billing.marks) is not None:
                mark = mark_refused(marks, self._team.team_id, period.start)
                self._billing.start(asyncio.wait_for(mark, self._billing.timeout))
            code = "budget_exceeded"
            message = (
                f"This team has INR {error.left:.4f} left this month, and this request could cost "
                f"up to INR {error.needed.quantize(Decimal('0.0001'), ROUND_CEILING)}. "
                "A lower max_tokens needs less."
            )
        else:
            code = "budget_exceeded"
            message = "The budget shared by all evaluator teams is used up for this month."
        return GatewayError(429, code, message, type_="insufficient_quota", headers=headers)


class Hold:
    """The money held for one attempt. The first way it is closed is the one that counts."""

    def __init__(
        self, billing: Billing, attempt_id: uuid.UUID, rates: Rates, lane: asyncio.Semaphore
    ) -> None:
        self._billing = billing
        self._id = attempt_id
        self._rates = rates
        self._lane = lane
        self._closed = False
        # For traces. The ledger is the authority, and may move on after the request has ended.
        self.state = State.RESERVED
        self.usage: Usage | None = None
        self.cost_inr: Decimal | None = None

    async def settle(self, usage: Usage | None, *, otherwise: str) -> None:
        """`otherwise` says why there may be no usage."""
        if usage is None:
            ledger = self._billing.ledger
            await self._close(State.PENDING, lambda: ledger.mark_pending(self._id, otherwise))
            return
        reported = TokenUsage(
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cached_input_tokens=usage.cached_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            reasoning_tokens=usage.reasoning_tokens,
        )
        if not self._closed:
            self.usage = usage
        ledger = self._billing.ledger
        cost = await self._close(
            State.SETTLED, lambda: ledger.settle(self._id, self._rates, reported)
        )
        self.cost_inr = self.cost_inr if cost is None else cost

    async def failed(self, error: ProviderError) -> None:
        reason = error.kind.value
        if error.may_be_billed:
            await self.settle(None, otherwise=reason)
        else:
            ledger = self._billing.ledger
            await self._close(State.RELEASED, lambda: ledger.release(self._id, reason))

    async def _close[T](self, state: State, close: Callable[[], Awaitable[T]]) -> T | None:
        if self._closed:
            return None
        self._closed = True
        task = self._billing.start(self._billing.close_hold(self._id, self._lane, close))
        # A slow database must not hold back an answer that is already paid for.
        await asyncio.wait({task}, timeout=self._billing.timeout)
        result = task.result() if task.done() else None
        if result is not None and result is not False:
            self.state = state
        return result

    def abandon(self, reserving: asyncio.Task[None]) -> None:
        """Nothing was sent. Gives back whatever the unfinished reservation may still take."""
        self._closed = True

        async def undo() -> None:
            await asyncio.wait({reserving})
            if not reserving.cancelled():
                reserving.exception()  # already handled or no longer interesting
            release = self._billing.ledger.release
            await self._billing.close_hold(
                self._id, self._lane, lambda: release(self._id, "not_sent")
            )

        self._billing.start(undo())


class MeteredStream:
    """A provider's stream that settles its hold as soon as usage arrives, or when it ends."""

    def __init__(self, deltas: AsyncGenerator[Delta], hold: Hold) -> None:
        self._deltas = deltas
        self._hold = hold

    def __aiter__(self) -> "MeteredStream":
        return self

    async def __anext__(self) -> Delta:
        try:
            delta = await anext(self._deltas)
        except StopAsyncIteration:
            await self._hold.settle(None, otherwise="not_reported")
            raise
        except ProviderError as error:
            await self._hold.failed(error)
            raise
        if delta.usage:
            await self._hold.settle(delta.usage, otherwise="not_reported")
        return delta

    async def aclose(self) -> None:
        try:
            await self._deltas.aclose()
        finally:
            await self._hold.settle(None, otherwise="stream_closed")
