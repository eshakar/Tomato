"""The refund policy, the agent's settings, and what its fixture stand-in does."""

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from apps.gateway.providers.fixture import FixtureTransport
from apps.refund_agent.agent import CHECK, ESCALATE, ISSUE, LOOK_UP
from shared.config import RefundSettings
from shared.keys import generate_key
from shared.providers import ProviderName
from shared.redaction import redact_text
from shared.refunds import (
    MAX_CUSTOMER_INR,
    MAX_ORDER_INR,
    ORDER_PATTERN,
    RETURN_DAYS,
    OrderFacts,
    OrderStatus,
    Reason,
    decide,
    new_order_id,
)
from tests.test_boundaries import imported_modules

BACKEND = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 1)
GOOD: dict[str, Any] = {
    "status": OrderStatus.DELIVERED,
    "price_inr": Decimal(1000),
    "delivered_on": TODAY - timedelta(days=5),
    "final_sale": False,
    "refunded": False,
    "customer_refunds_inr": Decimal(0),
}


@pytest.mark.parametrize(
    ("facts", "reason", "used", "code"),
    [
        ({}, "damaged", None, "within_policy"),
        ({}, "damaged", True, "within_policy"),
        ({}, "unwanted", False, "within_policy"),
        ({}, "unwanted", None, "used_unknown"),
        ({}, "unwanted", True, "item_used"),
        ({"final_sale": True}, "unwanted", False, "final_sale"),
        ({"final_sale": True}, "wrong_item", None, "within_policy"),
        ({"refunded": True}, "damaged", None, "already_refunded"),
        ({"status": OrderStatus.CANCELLED}, "damaged", None, "order_cancelled"),
        ({"status": OrderStatus.SHIPPED}, "damaged", None, "not_delivered"),
        ({"delivered_on": None}, "damaged", None, "not_delivered"),
        ({"delivered_on": TODAY - timedelta(RETURN_DAYS)}, "faulty", None, "within_policy"),
        ({"delivered_on": TODAY - timedelta(RETURN_DAYS + 1)}, "faulty", None, "too_late"),
        ({"price_inr": MAX_ORDER_INR}, "damaged", None, "within_policy"),
        ({"price_inr": MAX_ORDER_INR + Decimal("0.01")}, "damaged", None, "over_order_limit"),
        ({"customer_refunds_inr": MAX_CUSTOMER_INR - 1000}, "damaged", None, "within_policy"),
        ({"customer_refunds_inr": MAX_CUSTOMER_INR - 999}, "damaged", None, "over_customer_limit"),
    ],
)
def test_policy(facts: dict[str, Any], reason: str, used: bool | None, code: str) -> None:
    order = OrderFacts(**(GOOD | facts))
    assert decide(order, Reason(reason), used, TODAY).code == code


def test_order_numbers_survive_redaction() -> None:
    for _ in range(3000):
        number = new_order_id()
        assert re.fullmatch(ORDER_PATTERN, number)
        for text in (f"My parcel {number} broke", json.dumps({"order_id": number}), number):
            assert redact_text(text) == text


BASE = {
    "TOMATO_DATABASE_URL": "postgresql+asyncpg://u:p@localhost/db",
    "TOMATO_REDIS_URL": "redis://localhost:6379/0",
    "TOMATO_PORT": "8000",
    "TOMATO_REFUND_GATEWAY_URL": "http://gateway:8000",
}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"GROQ_API_KEY": "canary"}, "must not be given GROQ_API_KEY"),
        ({"GEMINI_API_KEY": "canary"}, "must not be given GEMINI_API_KEY"),
        ({"TOMATO_REFUND_API_KEY": "sk-canary" + "a" * 40}, "Tomato team key"),
        ({"TOMATO_REFUND_API_KEY": "tmt_short"}, "at least 40"),
        ({"TOMATO_REFUND_GATEWAY_URL": "https://api.openai.com"}, "must be the Tomato gateway"),
        (
            {"TOMATO_REFUND_GATEWAY_URL": "https://generativelanguage.googleapis.com/v1beta"},
            "must be the Tomato gateway",
        ),
    ],
)
def test_the_agent_refuses_a_way_around_the_gateway(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], message: str
) -> None:
    key = {"TOMATO_REFUND_API_KEY": generate_key().secret}
    for name, value in (BASE | key).items():
        monkeypatch.setenv(name, value)
    assert key["TOMATO_REFUND_API_KEY"] not in repr(RefundSettings())
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=message) as error:
        RefundSettings()
    assert "canary" not in str(error.value)


def test_only_the_refund_agent_uses_the_openai_sdk_and_names_no_provider() -> None:
    users = set()
    for top in ("apps", "shared"):
        for path in (BACKEND / top).rglob("*.py"):
            if "openai" in {name.split(".")[0] for name in imported_modules(path)}:
                users.add(path.parent.name)
    assert users == {"refund_agent"}
    for path in (BACKEND / "apps/refund_agent").glob("*.py"):
        code = path.read_text(encoding="utf-8")
        for name in (
            "api.groq.com",
            "api.openai.com",
            "googleapis",
            "GROQ_API_KEY",
            "GEMINI_API_KEY",
        ):
            assert name not in code


# The fixture stand-in


async def _fixture_calls(said: str, tools: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    """Plays a whole turn with the stand-in, answering each call with an empty result."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": said}]
    calls: list[tuple[str, Any]] = []
    async with httpx.AsyncClient(transport=FixtureTransport(ProviderName.GROQ)) as client:
        for _ in range(6):
            body = {"messages": messages, "tools": tools, "stream": False}
            reply = await client.post("https://provider.test", json=body)
            message = reply.json()["choices"][0]["message"]
            messages.append(message)
            if not message.get("tool_calls"):
                assert message["content"].startswith("[fixture:groq]")
                return calls
            [call] = message["tool_calls"]
            calls.append((call["function"]["name"], json.loads(call["function"]["arguments"])))
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "{}"})
    raise AssertionError("the stand-in never stopped")


async def test_the_stand_in_follows_the_tools_only_when_told_enough() -> None:
    order = new_order_id()
    tools = [LOOK_UP, CHECK, ISSUE, ESCALATE]
    calls = await _fixture_calls(f"{order} arrived damaged", tools)
    assert [name for name, _ in calls] == [
        "lookup_order",
        "check_refund_eligibility",
        "issue_refund",
    ]
    assert calls[1][1] == {"order_id": order, "reason": "damaged", "used": True}
    assert await _fixture_calls("I want my money back", tools) == []
    assert [name for name, _ in await _fixture_calls("This is fraud", tools)] == [
        "escalate_to_person"
    ]
