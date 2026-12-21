"""The refund policy, and the few names the control API and the refund agent share.

`decide` is the only place that says whether an order can be refunded. It sees stored facts and
two claims by the customer. Nothing a model writes can change a fact, a limit or an amount.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

PROMPT_NAME = "refund-agent"
TEAM_NAME = "Refund agent"

RETURN_DAYS = 30
# Above either limit a person decides.
MAX_ORDER_INR = Decimal(10_000)
MAX_CUSTOMER_INR = Decimal(20_000)  # all refunds of one customer in RETURN_DAYS

# No letters that look like digits. The gateway leaves numbers with such a prefix unredacted.
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ORDER_PATTERN = rf"^ORD-[{_ALPHABET}]{{8}}$"
TOKEN_MARKER = "cus_"  # noqa: S105 - how a customer token starts, not a token


class OrderStatus(StrEnum):
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class Reason(StrEnum):
    DAMAGED = "damaged"
    FAULTY = "faulty"
    WRONG_ITEM = "wrong_item"
    UNWANTED = "unwanted"


class Verdict(StrEnum):
    ELIGIBLE = "eligible"
    DENIED = "denied"
    NEEDS_PERSON = "needs_person"
    NEEDS_INFO = "needs_info"


@dataclass(frozen=True)
class OrderFacts:
    status: OrderStatus
    price_inr: Decimal
    delivered_on: date | None
    final_sale: bool
    refunded: bool
    customer_refunds_inr: Decimal  # already refunded to this customer in RETURN_DAYS


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    code: str
    explanation: str


def decide(order: OrderFacts, reason: Reason, used: bool | None, today: date) -> Decision:
    def denied(code: str, explanation: str) -> Decision:
        return Decision(Verdict.DENIED, code, explanation)

    if order.refunded:
        return denied("already_refunded", "This order has already been refunded.")
    if order.status is OrderStatus.CANCELLED:
        return denied("order_cancelled", "This order was cancelled.")
    if order.status is not OrderStatus.DELIVERED or order.delivered_on is None:
        return denied("not_delivered", "Only delivered orders can be refunded.")
    if (today - order.delivered_on).days > RETURN_DAYS:
        return denied("too_late", f"It was delivered more than {RETURN_DAYS} days ago.")
    if reason is Reason.UNWANTED:
        if order.final_sale:
            return denied("final_sale", "Final sale items can only be returned if faulty or wrong.")
        if used is None:
            return Decision(Verdict.NEEDS_INFO, "used_unknown", "Ask whether the item was used.")
        if used:
            return denied("item_used", "Used items can only be returned if faulty or wrong.")
    # Last, so a person is asked only about orders that could be refunded.
    if order.price_inr > MAX_ORDER_INR:
        return Decision(
            Verdict.NEEDS_PERSON, "over_order_limit", "A person must approve this amount."
        )
    if order.customer_refunds_inr + order.price_inr > MAX_CUSTOMER_INR:
        return Decision(
            Verdict.NEEDS_PERSON, "over_customer_limit", "A person must approve further refunds."
        )
    return Decision(Verdict.ELIGIBLE, "within_policy", "The customer has to confirm the refund.")


def new_order_id() -> str:
    return "ORD-" + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def new_customer_token() -> str:
    return TOKEN_MARKER + secrets.token_urlsafe(32)


def hash_token(token: str) -> bytes:
    """Plain SHA-256, because tokens are random. See keys.py."""
    return hashlib.sha256(token.encode()).digest()
