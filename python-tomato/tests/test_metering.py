"""Limits and billing through the whole gateway: HTTP in, scripted provider out, real PostgreSQL."""

import asyncio
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from openai import OpenAI, RateLimitError
from starlette.responses import JSONResponse

from shared.keys import hash_key
from shared.models import SpendAccount, UsageEntry
from tests.conftest import STOP, USAGE, Gateway, Upstream, answer, code, delta

HELLO: Any = [{"role": "user", "content": "hello"}]
# gpt-oss-20b: (100 x 0.17 + 600 x 0.085 + 300 x 0.17 + 50 x 0.36) / 1e6 USD, at INR 92.213.
# Groq charges nothing extra for writing to its cache, so those 300 cost the input price.
COST = Decimal("0.000137") * Decimal("92.213")


# What is billed


def test_a_reply_is_billed_from_the_providers_own_counts(
    gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer()
    assert gateway.post(gateway.team()[0]).status_code == 200
    reserved, settled = gateway.entries("reserved", "settled")
    assert settled.spend_inr == COST
    assert (settled.input_tokens, settled.output_tokens, settled.reasoning_tokens) == (1000, 50, 20)
    assert (settled.cached_input_tokens, settled.cache_write_tokens) == (600, 300)
    assert settled.spend_tokens == 1_050, "nothing is added twice"
    assert reserved.hold_inr == -settled.hold_inr > 0
    account = gateway.rows(SpendAccount)[0]
    assert (account.reserved_inr, account.spent_inr) == (0, COST)


@pytest.mark.parametrize("show_usage", [False, True])
def test_a_stream_is_billed_the_same_even_if_the_client_never_sees_usage(
    gateway: Gateway, upstream: Upstream, show_usage: bool
) -> None:
    upstream.stream(
        delta("a"), delta("b"), STOP, {"choices": [], "usage": USAGE}, "data: [DONE]\n\n"
    )
    options = {"stream_options": {"include_usage": True}} if show_usage else {}
    reply = gateway.post(gateway.team()[0], stream=True, **options)
    assert reply.text.endswith("data: [DONE]\n\n")
    assert ('"prompt_tokens":1000' in reply.text) == show_usage
    settled = gateway.entries("reserved", "settled")[1]
    assert (settled.spend_inr, settled.input_tokens, settled.output_tokens) == (COST, 1000, 50)


@pytest.mark.parametrize("model", ["openai/gpt-oss-20b", "gemini-3.8-flash"])
def test_the_reserved_output_is_enforced_by_the_provider(
    gateway: Gateway, upstream: Upstream, model: str
) -> None:
    upstream.reply = answer()
    key = gateway.team()[0]
    for asked, sent in ((None, 8_192), (100, 100), (10**6, 65_536)):
        gateway.post(key, model=model, **({"max_tokens": asked} if asked else {}))
        body = upstream.requests[-1]
        assert body.get("max_completion_tokens", body.get("max_tokens")) == sent
        assert gateway.rows(UsageEntry)[-2].hold_tokens > sent


def test_each_attempt_of_a_fallback_is_its_own_entry(gateway: Gateway, upstream: Upstream) -> None:
    replies = [lambda: JSONResponse({}, 500), answer()]
    upstream.reply = lambda: replies.pop(0)()
    reply = gateway.post(gateway.team()[0])
    assert reply.headers["x-tomato-provider"] == "gemini"
    rows = gateway.entries("reserved", "released", "reserved", "settled")
    assert [(r.attempt, r.provider) for r in rows] == [(1, "groq")] * 2 + [(2, "gemini")] * 2
    assert len({r.request_id for r in rows}) == 1
    assert rows[1].reason == "unavailable"


def test_both_generations_of_a_repair_are_billed(gateway: Gateway, upstream: Upstream) -> None:
    replies = [answer("not json " * 200), answer("{}")]
    upstream.reply = lambda: replies.pop(0)()
    schema = {"type": "json_schema", "json_schema": {"name": "r", "schema": {"type": "object"}}}
    reply = gateway.post(gateway.team()[0], response_format=schema)
    assert reply.json()["usage"]["total_tokens"] == 2_100
    first, settled, second, settled_again = gateway.entries(*["reserved", "settled"] * 2)
    assert settled.spend_inr == settled_again.spend_inr == COST
    assert second.hold_tokens - first.hold_tokens > 1_800, "the repair's longer prompt is reserved"


# When usage is unknown


def test_a_reply_without_usage_is_pending_and_never_guessed(
    gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer(usage=None)
    reply = gateway.post(gateway.team()[0])
    assert reply.status_code == 200 and reply.json()["usage"] is None
    pending = gateway.entries("reserved", "pending")[1]
    assert (pending.reason, pending.spend_inr, pending.input_tokens) == ("not_reported", 0, None)
    assert gateway.rows(SpendAccount)[0].reserved_inr > 0, "the money stays held"


def test_a_client_that_leaves_mid_stream(gateway: Gateway, upstream: Upstream) -> None:
    upstream.stream(delta("a"), then_hang=True)
    headers = {"Authorization": f"Bearer {gateway.team()[0]}"}
    body = {"model": "openai/gpt-oss-20b", "messages": HELLO, "stream": True}
    path = f"{gateway.url}/v1/chat/completions"
    with httpx.Client(trust_env=False) as client:
        with client.stream("POST", path, json=body, headers=headers) as reply:
            next(reply.iter_lines())
    assert upstream.disconnected.wait(5)
    assert gateway.entries("reserved", "pending")[1].reason == "stream_closed"


def test_a_client_that_leaves_before_the_reply(gateway: Gateway, upstream: Upstream) -> None:
    key = gateway.team()[0]
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(
            f"{gateway.url}/v1/chat/completions",
            json={"model": "openai/gpt-oss-20b", "messages": HELLO, "stop": "hang"},
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(10, read=1),
            trust_env=False,
        )
    assert upstream.disconnected.wait(5)
    assert gateway.entries("reserved", "pending")[1].reason == "cancelled"


def test_a_stream_that_breaks_is_pending(gateway: Gateway, upstream: Upstream) -> None:
    upstream.stream(delta("a"))  # no finish reason and no usage
    assert "error" in gateway.post(gateway.team()[0], stream=True).text
    assert gateway.entries("reserved", "pending")[1].reason == "connection"


def test_a_provider_that_cannot_be_reached_costs_nothing(start: Callable[..., Gateway]) -> None:
    gateway = start(TOMATO_GROQ_BASE_URL="http://127.0.0.1:1", TOMATO_PROVIDER_MAX_ATTEMPTS="1")
    assert gateway.post(gateway.team()[0]).status_code == 503
    assert gateway.entries("reserved", "released")[1].reason == "connection"


def test_the_gateway_reconciles_by_itself(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    upstream.reply = answer(usage=None)
    gateway = start(TOMATO_BILLING_PENDING_SECONDS="0", TOMATO_BILLING_RECONCILE_SECONDS="0.1")
    gateway.post(gateway.team()[0])
    reserved, _, estimated = gateway.entries("reserved", "pending", "estimated")
    assert estimated.spend_inr == reserved.hold_inr and estimated.input_tokens is None


def test_a_database_failure_while_settling_does_not_lose_the_reply(
    gateway: Gateway, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream.reply = answer()
    ledger = gateway.app.state.billing.ledger
    settle, failures = ledger.settle, [OSError("down"), OSError("down")]

    async def flaky(*args: Any) -> Any:
        if failures:
            raise failures.pop()
        return await settle(*args)

    monkeypatch.setattr(ledger, "settle", flaky)
    assert gateway.post(gateway.team()[0]).status_code == 200
    assert gateway.entries("reserved", "settled")[1].spend_inr == COST


def test_no_budget_check_means_no_provider_call(
    gateway: Gateway, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(_: Any) -> None:
        raise OSError("canary-host down")

    monkeypatch.setattr(gateway.app.state.billing.ledger, "reserve", down)
    reply = gateway.post(gateway.team()[0])
    assert code(reply) == (503, "service_unavailable") and "canary" not in reply.text
    assert upstream.requests == []


# Limits


def test_a_stuck_budget_row_does_not_stop_other_teams(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    upstream.reply = answer()
    gateway = start(TOMATO_DATABASE_CONNECTIONS="3")
    [stuck], [other] = gateway.team(), gateway.team()
    assert [gateway.post(key).status_code for key in (stuck, other)] == [200, 200]

    async def hold_the_row() -> tuple[list[int], int, float]:
        db = await asyncpg.connect(gateway.database.replace("+asyncpg", "", 1))
        lock = db.transaction()
        await lock.start()
        await db.execute(
            "SELECT 1 FROM spend_accounts a JOIN api_keys k ON k.team_id = a.account_id "
            "WHERE k.key_hash = $1 FOR UPDATE OF a",
            hash_key(stuck),
        )
        waiting = [asyncio.create_task(asyncio.to_thread(gateway.post, stuck)) for _ in range(6)]
        await asyncio.sleep(1)
        began = time.monotonic()
        reply = await asyncio.to_thread(gateway.post, other)
        took = time.monotonic() - began
        await lock.rollback()
        await db.close()
        return [(await task).status_code for task in waiting], reply.status_code, took

    late, status, took = asyncio.run(hold_the_row())
    assert status == 200 and took < 4, "one team may not use up every connection"
    assert set(late) == {200}, "and its own requests go on once the row is free"


def test_zero_budget_never_reaches_a_provider(gateway: Gateway, upstream: Upstream) -> None:
    reply = gateway.post(gateway.team(monthly_budget_inr=0)[0])
    assert code(reply) == (429, "budget_exceeded")
    assert reply.json()["error"]["type"] == "insufficient_quota"
    assert "retry-after" not in reply.headers, "waiting would not help"
    assert upstream.requests == [] and gateway.rows(UsageEntry) == []


def test_each_limit_has_its_own_code_and_the_sdk_does_not_repeat_it(
    gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer()
    for config, expected in (
        ({"monthly_token_cap": 1_000}, "token_cap_exceeded"),
        ({"monthly_budget_inr": Decimal("0.001")}, "budget_exceeded"),
    ):
        key = gateway.team(**config, rpm=5)[0]
        client = OpenAI(base_url=f"{gateway.url}/v1", api_key=key)
        with pytest.raises(RateLimitError) as caught:
            client.chat.completions.create(model="auto", messages=HELLO)
        assert caught.value.code == expected
        headers = caught.value.response.headers
        assert 0 < int(headers["retry-after"]) <= 31 * 86_400
        assert headers["x-ratelimit-remaining-requests"] == "4", "sent once, with no retries"
    assert upstream.requests == []


def test_a_lower_max_tokens_fits_a_small_budget(gateway: Gateway, upstream: Upstream) -> None:
    upstream.reply = answer()
    key = gateway.team(monthly_budget_inr=Decimal("0.1"))[0]
    assert code(gateway.post(key)) == (429, "budget_exceeded")
    assert gateway.post(key, max_tokens=100).status_code == 200


def test_a_cheaper_model_is_used_when_the_first_no_longer_fits(
    gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer()
    # Holding 8,192 output tokens costs about INR 0.54 on gpt-oss-120b and 0.27 on gpt-oss-20b.
    key = gateway.team(monthly_budget_inr="0.40")[0]
    reply = gateway.post(key, model="openai/gpt-oss-120b")
    assert (reply.status_code, reply.json()["model"]) == (200, "openai/gpt-oss-20b")


def test_two_keys_share_a_budget_but_not_a_rate_limit(gateway: Gateway, upstream: Upstream) -> None:
    """Room for two reservations. Eight calls at once, from two keys, get exactly two."""
    # Nobody gets a reply until the others have been decided, so all reservations overlap.
    upstream.reply = answer()
    upstream.gate = release = threading.Event()
    one = 8_192 + 100
    keys = gateway.team(keys=2, monthly_token_cap=2 * one, rpm=4)
    with ThreadPoolExecutor(8) as pool:
        calls = [pool.submit(gateway.post, keys[i % 2]) for i in range(8)]
        deadline = time.monotonic() + 15
        while sum(call.done() for call in calls) < 6 and time.monotonic() < deadline:
            time.sleep(0.02)
        release.set()
        results = [call.result() for call in calls]
    assert sorted(r.status_code for r in results) == [200] * 2 + [429] * 6
    assert {code(r)[1] for r in results if r.status_code == 429} == {"token_cap_exceeded"}
    assert len(upstream.requests) == 2
    assert [code(gateway.post(key))[1] for key in keys] == ["rate_limit_exceeded"] * 2


def test_requests_a_minute(gateway: Gateway, upstream: Upstream) -> None:
    upstream.reply = answer()
    first, second = gateway.team(keys=2, rpm=3, blocked_topics=["gambling"])
    assert gateway.post(first, messages=[]).status_code == 400, "invalid requests count too"
    casino = [{"role": "user", "content": "best casino?"}]
    assert code(gateway.post(first, messages=casino)) == (400, "blocked_topic")
    third = gateway.post(first)
    assert (third.status_code, third.headers["x-ratelimit-remaining-requests"]) == (200, "0")
    refused = gateway.post(first)
    assert code(refused) == (429, "rate_limit_exceeded")
    assert refused.json()["error"]["type"] == "rate_limit_error"
    assert 0 < int(refused.headers["retry-after"]) <= 60
    assert gateway.post(second).status_code == 200, "another key has its own window"
    assert len(upstream.requests) == 2


def test_the_ledger_holds_no_request_text(gateway: Gateway, upstream: Upstream) -> None:
    upstream.reply = answer("canary-reply")
    message = [{"role": "user", "content": "canary-prompt"}]
    gateway.post(gateway.team()[0], messages=message)
    rows = [row._asdict() for row in gateway.entries("reserved", "settled")]
    assert "canary" not in json.dumps(rows, default=str)
