"""Orders, proposals, refunds and conversations. All rules are enforced here, in transactions.

Every function takes the customer's id from their token, never from a model. An order of another
customer behaves exactly like one that does not exist. No real money moves anywhere.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.models import (
    Refund,
    RefundConversation,
    RefundCustomer,
    RefundEscalation,
    RefundOrder,
    RefundProposal,
    RefundStep,
)
from shared.refunds import (
    RETURN_DAYS,
    TOKEN_MARKER,
    Decision,
    OrderFacts,
    OrderStatus,
    Reason,
    Verdict,
    decide,
    hash_token,
)

PROPOSAL_LIFETIME = timedelta(minutes=30)


class RefundError(Exception):
    """Safe to show to the customer."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


NOT_FOUND = "There is no such conversation."


@dataclass
class StepRecord:
    """One line of the timeline. Holds codes and ids, never message text or raw arguments."""

    kind: str  # model, tool or customer
    name: str
    outcome: str
    step: int
    duration_ms: int = 0
    order_id: str | None = None
    request_id: str | None = None
    prompt_version: str | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class Turn:
    conversation_id: uuid.UUID
    customer_id: uuid.UUID
    token: uuid.UUID  # only its holder may finish the turn
    number: int
    steps_before: int
    messages: list[dict[str, Any]]
    checks: dict[str, Any]


class RefundStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        zone: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.sessions = sessions
        self._zone = ZoneInfo(zone)
        self._clock = clock

    def _today(self) -> date:
        return self._clock().astimezone(self._zone).date()

    async def customer(self, token: str) -> RefundCustomer | None:
        if not token.startswith(TOKEN_MARKER) or len(token) > 100:
            return None
        async with self.sessions() as session:
            return await session.scalar(
                select(RefundCustomer).where(
                    RefundCustomer.token_hash == hash_token(token),
                    RefundCustomer.expires_at > self._clock(),
                )
            )

    async def _lock_customer(self, session: AsyncSession, customer_id: uuid.UUID) -> None:
        """Always the first lock, so transactions of one customer queue up instead of deadlocking
        and two confirmations cannot both pass the customer's limit."""
        await session.execute(
            select(RefundCustomer.id).where(RefundCustomer.id == customer_id).with_for_update()
        )

    async def _locked(
        self, session: AsyncSession, customer_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> RefundConversation:
        return await self._conversation(session, customer_id, conversation_id, lock=True)

    # Orders

    async def orders(self, customer_id: uuid.UUID) -> list[tuple[RefundOrder, bool]]:
        """With whether each has been refunded."""
        query = (
            select(RefundOrder, Refund.id.is_not(None))
            .outerjoin(Refund, Refund.order_id == RefundOrder.id)
            .where(RefundOrder.customer_id == customer_id)
            .order_by(RefundOrder.created_at, RefundOrder.id)
            .limit(200)
        )
        async with self.sessions() as session:
            return [(order, refunded) for order, refunded in await session.execute(query)]

    async def _order(
        self, session: AsyncSession, customer_id: uuid.UUID, order_id: str, *, lock: bool = False
    ) -> RefundOrder | None:
        query = select(RefundOrder).where(
            RefundOrder.id == order_id, RefundOrder.customer_id == customer_id
        )
        order: RefundOrder | None = await session.scalar(query.with_for_update() if lock else query)
        return order

    async def _facts(self, session: AsyncSession, order: RefundOrder) -> OrderFacts:
        refunded = await session.scalar(select(Refund.id).where(Refund.order_id == order.id))
        recent = await session.scalar(
            select(func.coalesce(func.sum(Refund.amount_inr), 0)).where(
                Refund.customer_id == order.customer_id,
                Refund.created_at > self._clock() - timedelta(days=RETURN_DAYS),
            )
        )
        return OrderFacts(
            status=OrderStatus(order.status),
            price_inr=order.price_inr,
            delivered_on=order.delivered_on,
            final_sale=order.final_sale,
            refunded=refunded is not None,
            customer_refunds_inr=Decimal(recent or 0),
        )

    async def look_up(
        self, customer_id: uuid.UUID, order_id: str
    ) -> tuple[RefundOrder, OrderFacts, date] | None:
        async with self.sessions() as session:
            order = await self._order(session, customer_id, order_id)
            if order is None:
                return None
            return order, await self._facts(session, order), self._today()

    async def check(
        self, customer_id: uuid.UUID, order_id: str, reason: Reason, used: bool | None
    ) -> Decision | None:
        async with self.sessions() as session:
            order = await self._order(session, customer_id, order_id)
            if order is None:
                return None
            return decide(await self._facts(session, order), reason, used, self._today())

    # Proposals and refunds

    async def propose(
        self, turn: Turn, order_id: str, reason: Reason, used: bool | None
    ) -> tuple[Decision, RefundProposal | None] | None:
        """Prepares a refund for the customer to confirm. Repeating it returns the same one."""
        async with self.sessions.begin() as session:
            await self._lock_customer(session, turn.customer_id)
            order = await self._order(session, turn.customer_id, order_id, lock=True)
            if order is None:
                return None
            decision = decide(await self._facts(session, order), reason, used, self._today())
            if decision.verdict is not Verdict.ELIGIBLE:
                return decision, None
            open_one = await session.scalar(
                select(RefundProposal).where(
                    RefundProposal.order_id == order.id, RefundProposal.status == "open"
                )
            )
            if open_one:
                if (
                    open_one.conversation_id == turn.conversation_id
                    and open_one.expires_at > self._clock()
                    and (open_one.reason, open_one.used) == (reason.value, used)
                ):
                    return decision, open_one
                open_one.status = "replaced"
                await session.flush()
            proposal = RefundProposal(
                conversation_id=turn.conversation_id,
                order_id=order.id,
                amount_inr=order.price_inr,  # from the order, never from the model
                reason=reason.value,
                used=used,
                status="open",
                expires_at=self._clock() + PROPOSAL_LIFETIME,
            )
            session.add(proposal)
            await session.flush()
            return decision, proposal

    async def answer_proposal(
        self,
        customer_id: uuid.UUID,
        conversation_id: uuid.UUID,
        proposal_id: uuid.UUID,
        amount_inr: Decimal | None,
    ) -> tuple[Refund | None, bool]:
        """Confirms with the amount the customer saw, or declines with None. Returns the refund,
        and whether it already existed. Everything is checked again here."""
        async with self.sessions.begin() as session:
            await self._lock_customer(session, customer_id)
            conversation = await self._locked(session, customer_id, conversation_id)
            proposal = await session.scalar(
                select(RefundProposal)
                .where(
                    RefundProposal.id == proposal_id,
                    RefundProposal.conversation_id == conversation_id,
                )
                .with_for_update()
            )
            if proposal is None:
                raise RefundError(404, "not_found", "There is no such refund to confirm.")
            if amount_inr is not None and amount_inr != proposal.amount_inr:
                raise RefundError(409, "amount_changed", "The amount is different. Reload first.")
            if proposal.status == "confirmed" and amount_inr is not None:
                done = await session.scalar(select(Refund).where(Refund.proposal_id == proposal.id))
                return done, True
            if proposal.status == "declined" and amount_inr is None:
                return None, True
            if proposal.status != "open":
                raise RefundError(409, f"already_{proposal.status}", "This is no longer open.")
            if conversation.busy_until and conversation.busy_until > self._clock():
                raise RefundError(409, "busy", "The assistant is still answering. Try again soon.")
            # A turn that outlived its lease must not overwrite what is added here.
            conversation.busy_token = conversation.busy_until = None
            refund, refused = None, None
            if amount_inr is None:
                proposal.status, outcome = "declined", "declined"
                text = f"You chose not to refund order {proposal.order_id}."
            else:
                refused = await self._refusal(session, customer_id, proposal)
                if refused:
                    proposal.status, outcome = "refused", refused.code
                    text = f"Order {proposal.order_id} can't be refunded. {refused.explanation}"
                else:
                    refund = Refund(
                        order_id=proposal.order_id,
                        proposal_id=proposal.id,
                        customer_id=customer_id,
                        amount_inr=proposal.amount_inr,
                    )
                    session.add(refund)
                    proposal.status, outcome = "confirmed", "refund_issued"
                    text = (
                        f"The refund of INR {proposal.amount_inr} for order {proposal.order_id} "
                        "has been issued. This is a demo, so no money moved."
                    )
            conversation.messages = [*conversation.messages, {"role": "assistant", "content": text}]
            conversation.steps += 1
            session.add(
                RefundStep(
                    conversation_id=conversation.id,
                    at=self._clock(),
                    turn=conversation.turns,
                    step=conversation.steps,
                    kind="customer",
                    name="confirm_refund" if amount_inr is not None else "decline_refund",
                    outcome=outcome,
                    order_id=proposal.order_id,
                    duration_ms=0,
                )
            )
            await session.flush()
        if refused:  # raised after the commit, so the refusal is on record
            raise RefundError(409, refused.code, refused.explanation)
        return refund, False

    async def _refusal(
        self, session: AsyncSession, customer_id: uuid.UUID, proposal: RefundProposal
    ) -> Decision | None:
        if proposal.expires_at <= self._clock():
            return Decision(Verdict.DENIED, "expired", "The offer has expired. Ask again.")
        order = await self._order(session, customer_id, proposal.order_id, lock=True)
        if order is None or order.price_inr != proposal.amount_inr:
            return Decision(Verdict.DENIED, "order_changed", "The order has changed. Ask again.")
        facts = await self._facts(session, order)
        decision = decide(facts, Reason(proposal.reason), proposal.used, self._today())
        return None if decision.verdict is Verdict.ELIGIBLE else decision

    async def escalate(self, conversation_id: uuid.UUID, topic: str, order_id: str | None) -> None:
        """One request for a person per conversation. `order_id` must be the customer's own."""
        async with self.sessions.begin() as session:
            await session.execute(
                insert(RefundEscalation)
                .values(conversation_id=conversation_id, topic=topic, order_id=order_id)
                .on_conflict_do_nothing()
            )

    # Conversations

    async def start_conversation(self, customer_id: uuid.UUID, most: int) -> RefundConversation:
        async with self.sessions.begin() as session:
            await self._lock_customer(session, customer_id)
            count = await session.scalar(
                select(func.count())
                .select_from(RefundConversation)
                .where(RefundConversation.customer_id == customer_id)
            )
            if (count or 0) >= most:
                raise RefundError(429, "too_many_conversations", "Continue an earlier one.")
            conversation = RefundConversation(
                customer_id=customer_id, messages=[], checks={}, turns=0, steps=0
            )
            session.add(conversation)
            await session.flush()
            return conversation

    async def _conversation(
        self,
        session: AsyncSession,
        customer_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> RefundConversation:
        query = select(RefundConversation).where(
            RefundConversation.id == conversation_id,
            RefundConversation.customer_id == customer_id,
        )
        found: RefundConversation | None = await session.scalar(
            query.with_for_update() if lock else query
        )
        if found is None:
            raise RefundError(404, "not_found", NOT_FOUND)
        return found

    async def read(
        self, customer_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> tuple[RefundConversation, RefundProposal | None, bool, list[RefundStep]]:
        """The conversation, its open proposal, whether a person was asked, and the timeline."""
        async with self.sessions() as session:
            conversation = await self._conversation(session, customer_id, conversation_id)
            proposal = await session.scalar(
                select(RefundProposal)
                .where(
                    RefundProposal.conversation_id == conversation_id,
                    RefundProposal.status == "open",
                    RefundProposal.expires_at > self._clock(),
                )
                .order_by(RefundProposal.created_at.desc())
                .limit(1)
            )
            escalated = await session.get(RefundEscalation, conversation_id)
            steps = await session.scalars(
                select(RefundStep)
                .where(RefundStep.conversation_id == conversation_id)
                .order_by(RefundStep.id)
            )
            return conversation, proposal, escalated is not None, list(steps)

    async def begin_turn(
        self,
        customer_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        most_turns: int,
        lease: timedelta,
    ) -> Turn:
        now, token = self._clock(), uuid.uuid4()
        async with self.sessions.begin() as session:
            conversation = await self._locked(session, customer_id, conversation_id)
            if conversation.busy_until and conversation.busy_until > now:
                raise RefundError(409, "busy", "The assistant is still answering. Try again soon.")
            if conversation.turns >= most_turns:
                raise RefundError(409, "conversation_full", "Start a new conversation to go on.")
            conversation.turns += 1
            conversation.busy_token, conversation.busy_until = token, now + lease
            return Turn(
                conversation_id=conversation.id,
                customer_id=customer_id,
                token=token,
                number=conversation.turns,
                steps_before=conversation.steps,
                messages=list(conversation.messages),
                checks=dict(conversation.checks),
            )

    async def end_turn(
        self,
        turn: Turn,
        messages: list[dict[str, Any]],
        checks: dict[str, Any],
        steps: list[StepRecord],
    ) -> bool:
        """Saves a whole turn at once, so the history never holds half a tool exchange. False if
        the turn took so long that another one has begun."""
        async with self.sessions.begin() as session:
            mine = await session.scalar(
                update(RefundConversation)
                .where(
                    RefundConversation.id == turn.conversation_id,
                    RefundConversation.busy_token == turn.token,
                )
                .values(
                    messages=turn.messages + messages,
                    checks=turn.checks | checks,
                    steps=turn.steps_before + max((s.step for s in steps), default=0),
                    busy_token=None,
                    busy_until=None,
                )
                .returning(RefundConversation.id)
            )
            if mine is None:
                return False
            session.add_all(
                RefundStep(
                    conversation_id=turn.conversation_id,
                    at=step.at,
                    turn=turn.number,
                    step=turn.steps_before + step.step,
                    kind=step.kind,
                    name=step.name[:200],
                    outcome=step.outcome[:64],
                    order_id=step.order_id,
                    request_id=step.request_id and step.request_id[:64],
                    prompt_version=step.prompt_version and step.prompt_version[:200],
                    duration_ms=step.duration_ms,
                )
                for step in steps
            )
            return True
