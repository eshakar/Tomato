"""The semantic cache through the whole gateway: real encoder, real pgvector, scripted provider."""

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import OpenAI
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.responses import JSONResponse, Response

from apps.gateway.cache import SemanticCache
from shared.config import GatewaySettings
from shared.models import CacheCount, CacheEntry, Team, UsageEntry
from tests.conftest import STOP, USAGE, Gateway, Upstream, answer, code, delta

Start = Callable[..., Gateway]
QUESTION = "What is photosynthesis?"
PARAPHRASE = "Can you explain what photosynthesis is?"


def cache_of(gateway: Gateway) -> SemanticCache:
    cache: SemanticCache = gateway.app.state.cache
    return cache


def ready(gateway: Gateway) -> Gateway:
    deadline = time.monotonic() + 30
    while reason := cache_of(gateway)._encoder.not_ready:
        assert reason == "warming_up", "run scripts/setup.ps1 to download the encoder"
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return gateway


@pytest.fixture
def cached(start: Start, upstream: Upstream) -> Gateway:
    upstream.reply = answer("Plants make sugar from light.")
    return ready(start())


def ask(gateway: Gateway, key: str, question: str = QUESTION, **body: Any) -> httpx.Response:
    return gateway.post(key, messages=[{"role": "user", "content": question}], **body)


def result(reply: httpx.Response) -> str:
    assert reply.status_code == 200, reply.text
    return reply.headers["x-tomato-cache"]


def stored(gateway: Gateway, count: int = 1) -> list[Any]:
    """Answers are stored just after the reply is sent, so wait for them."""
    deadline = time.monotonic() + 8
    while len(rows := gateway.rows(CacheEntry)) != count:
        assert time.monotonic() < deadline, f"{len(rows)} entries"
        time.sleep(0.02)
    return rows


def nothing_stored(gateway: Gateway) -> None:
    deadline = time.monotonic() + 8
    while cache_of(gateway)._writes:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert gateway.rows(CacheEntry) == []


def fill(gateway: Gateway, key: str) -> None:
    assert result(ask(gateway, key)) == "miss; reason=no_match"
    stored(gateway)


# Hits


def test_a_paraphrase_is_answered_without_a_provider(cached: Gateway, upstream: Upstream) -> None:
    key = cached.team()[0]
    first = ask(cached, key)
    stored(cached)
    second = ask(cached, key, PARAPHRASE)
    assert result(second).startswith("hit; similarity=0.9")
    assert len(upstream.requests) == 1
    a, b = first.json(), second.json()
    assert a["choices"] == b["choices"] and a["model"] == b["model"]
    assert a["id"] != b["id"]
    assert first.headers["x-request-id"] != second.headers["x-request-id"]
    assert b["usage"]["total_tokens"] == 0, "nothing was generated"
    assert second.headers["x-tomato-attempts"] == "none"
    assert len(cached.rows(UsageEntry)) == 2, "only the first call is in the ledger"


@pytest.mark.parametrize("stream_first", [True, False])
def test_streams_and_complete_replies_share_answers(
    cached: Gateway, upstream: Upstream, stream_first: bool
) -> None:
    if stream_first:
        usage = {"choices": [], "usage": USAGE}
        upstream.stream(delta("Plants "), delta("eat light."), STOP, usage, "data: [DONE]\n\n")
    key = cached.team()[0]
    ask(cached, key, stream=stream_first)
    answer_text = stored(cached)[0].answer
    assert ask(cached, key).json()["choices"][0]["message"]["content"] == answer_text
    client = OpenAI(base_url=f"{cached.url}/v1", api_key=key)
    chunks = list(
        client.chat.completions.create(
            model="openai/gpt-oss-20b",
            messages=[{"role": "user", "content": PARAPHRASE}],
            stream=True,
            stream_options={"include_usage": True},
        )
    )
    said = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert said == answer_text
    assert [c.choices[0].finish_reason for c in chunks if c.choices][-1] == "stop"
    assert chunks[-1].usage and chunks[-1].usage.total_tokens == 0
    assert len({chunk.id for chunk in chunks}) == 1
    raw = ask(cached, key, stream=True)
    assert raw.headers["content-type"].startswith("text/event-stream")
    assert raw.text.endswith("data: [DONE]\n\n")
    assert len(upstream.requests) == 1


def test_a_hit_still_counts_as_a_request_and_obeys_policy(cached: Gateway) -> None:
    key = cached.team(rpm=3, blocked_topics=["gambling"])[0]
    fill(cached, key)
    assert result(ask(cached, key)).startswith("hit")
    assert code(ask(cached, key, "What is gambling?")) == (400, "blocked_topic")
    assert code(ask(cached, key)) == (429, "rate_limit_exceeded")


# Misses


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ("Why is sugar good for plants?", "Why is sugar not good for plants?", "negation"),
        ("What is 15 percent of 200?", "What is 15 percent of 250?", "numbers"),
        ("How do I enable dark mode?", "How do I disable dark mode?", "wording"),
        ("How do I convert km to miles?", "How do I convert miles to km?", "wording"),
    ],
)
def test_a_near_miss_gets_its_own_answer(
    cached: Gateway, upstream: Upstream, first: str, second: str, reason: str
) -> None:
    # The lowest threshold allowed, so that only the word rules can refuse.
    key = cached.team(cache_similarity_threshold="0.5")[0]
    ask(cached, key, first)
    stored(cached)
    assert result(ask(cached, key, second)).startswith(f"miss; reason={reason}; similarity=")
    assert len(upstream.requests) == 2


def test_an_answer_expires(cached: Gateway) -> None:
    key = cached.team(cache_ttl_seconds=60)[0]
    fill(cached, key)
    cache, now = cache_of(cached), datetime.now(UTC)
    cache._clock = lambda: now + timedelta(seconds=55)
    assert result(ask(cached, key)).startswith("hit")
    cache._clock = lambda: now + timedelta(seconds=61)
    assert result(ask(cached, key)) == "miss; reason=no_match"


def test_changed_settings_apply_to_answers_already_stored(cached: Gateway) -> None:
    key = cached.team(cache_ttl_seconds=3600)[0]
    fill(cached, key)

    def change(**values: Any) -> None:
        async def run(db: Any) -> None:
            await db.execute(update(Team).values(**values))

        cached._query(run)
        time.sleep(0.3)  # the notification to the gateway

    assert result(ask(cached, key, PARAPHRASE)).startswith("hit")
    change(cache_similarity_threshold=1)
    assert result(ask(cached, key, PARAPHRASE)) == "miss; reason=no_match"
    assert result(ask(cached, key)).startswith("hit"), "the same words are always similar enough"
    change(cache_ttl_seconds=1)
    cache_of(cached)._clock = lambda: datetime.now(UTC) + timedelta(seconds=30)
    assert result(ask(cached, key)).startswith("miss"), "a shorter lifetime also applies"
    change(cache_enabled=False)
    assert result(ask(cached, key)) == "bypass; reason=disabled_for_team"


def test_teams_never_see_each_others_answers(cached: Gateway, upstream: Upstream) -> None:
    first, second = cached.team()[0], cached.team()[0]
    fill(cached, first)
    assert result(ask(cached, second)) == "miss; reason=no_match"
    assert len(upstream.requests) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"model": "gemini-3.8-flash"},
        {"max_tokens": 50},
        {"stop": "."},
        {"headers": {"Accept-Language": "en-GB"}},
        {"system": "Answer like a pirate."},
    ],
    ids=str,
)
def test_anything_that_could_change_the_answer_separates_it(
    cached: Gateway, upstream: Upstream, change: dict[str, Any]
) -> None:
    key = cached.team()[0]

    def send(system: str = "Answer briefly.", **body: Any) -> httpx.Response:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": QUESTION},
        ]
        return cached.post(key, messages=messages, **body)

    send()
    stored(cached)
    assert result(send()).startswith("hit")
    assert result(send(**change)) == "miss; reason=no_match"
    assert len(upstream.requests) == 2


def test_questions_that_miss_together_store_one_answer(cached: Gateway, upstream: Upstream) -> None:
    key = cached.team()[0]
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: ask(cached, key), range(8)))
    assert all(reply.status_code == 200 for reply in replies)
    stored(cached, 1)
    calls = len(upstream.requests)
    assert calls == sum(not result(reply).startswith("hit") for reply in replies)
    assert result(ask(cached, key)).startswith("hit") and len(upstream.requests) == calls


# What is never stored


def _reply(content: str = "ok", finish: str = "stop", **message: Any) -> Callable[[], Response]:
    choice = {"message": {"content": content, **message}, "finish_reason": finish}
    return lambda: JSONResponse({"choices": [choice], "usage": USAGE})


@pytest.mark.parametrize(
    "reply",
    [
        _reply("Cut off", finish="length"),
        _reply("", finish="content_filter"),
        _reply(refusal="I cannot help with that."),
        _reply("Call 98765 43210 for details."),
        _reply("  "),
        lambda: JSONResponse({}, 500),
    ],
    ids=["length", "filter", "refusal", "personal data", "empty", "error"],
)
def test_unusable_answers_are_not_stored(
    cached: Gateway, upstream: Upstream, reply: Callable[[], Response]
) -> None:
    upstream.reply = reply
    ask(cached, cached.team()[0])
    nothing_stored(cached)


def test_a_fallbacks_answer_is_not_stored(cached: Gateway, upstream: Upstream) -> None:
    key, replies = cached.team()[0], [lambda: JSONResponse({}, 500), answer("from the fallback")]
    upstream.reply = lambda: replies.pop(0)()
    assert ask(cached, key).headers["x-tomato-provider"] == "gemini"
    nothing_stored(cached)


def test_a_broken_stream_is_not_stored(cached: Gateway, upstream: Upstream) -> None:
    upstream.stream(delta("Plants "))
    assert '"error"' in ask(cached, cached.team()[0], stream=True).text
    nothing_stored(cached)


def test_a_stream_the_client_left_is_not_stored(cached: Gateway, upstream: Upstream) -> None:
    upstream.stream(delta("Plants "), then_hang=True)
    body = {"model": "auto", "messages": [{"role": "user", "content": QUESTION}], "stream": True}
    headers = {"Authorization": f"Bearer {cached.team()[0]}"}
    path = f"{cached.url}/v1/chat/completions"
    with httpx.Client(trust_env=False) as client:
        with client.stream("POST", path, json=body, headers=headers) as reply:
            next(reply.iter_lines())
    assert upstream.disconnected.wait(5)
    nothing_stored(cached)


# What never uses the cache

TOOL = {"type": "function", "function": {"name": "f"}}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "r", "schema": {"type": "object"}}}
TURNS = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "hello"},
    {"role": "user", "content": QUESTION},
]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"tools": [TOOL]}, "tools"),
        ({"response_format": SCHEMA}, "response_format"),
        ({"response_format": {"type": "json_object"}}, "response_format"),
        ({"temperature": 0.7}, "sampling"),
        ({"messages": TURNS}, "several_turns"),
        ({"headers": {"Cache-Control": "no-cache"}}, "requested"),
        (
            {"messages": [{"role": "user", "content": "Who is a@example.com?"}]},
            "personal_data",
        ),
        (
            {"messages": [{"role": "user", "content": "What is the refund policy?"}]},
            "transaction",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_unsuitable_requests_bypass_the_cache(
    cached: Gateway, upstream: Upstream, body: dict[str, Any], reason: str
) -> None:
    upstream.reply = answer("{}")
    key, body = cached.team()[0], {"messages": TURNS[-1:]} | body
    for _ in range(2):
        assert result(cached.post(key, **body)) == f"bypass; reason={reason}"
    assert len(upstream.requests) == 2
    nothing_stored(cached)


def test_chaos_is_never_hidden_by_a_hit(start: Start, upstream: Upstream) -> None:
    upstream.reply = answer()
    gateway = ready(start(TOMATO_EVAL_ENABLED="true"))
    key = gateway.team()[0]
    fill(gateway, key)
    reply = ask(gateway, key, headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert result(reply) == "bypass; reason=chaos"
    assert reply.headers["x-tomato-provider"] == "gemini"
    stored(gateway, 1)


# When something is broken


def test_a_missing_encoder_only_turns_the_cache_off(start: Start, tmp_path: Path) -> None:
    gateway = start(TOMATO_ENCODER_FOLDER=str(tmp_path))
    deadline = time.monotonic() + 10
    while cache_of(gateway)._encoder.not_ready == "warming_up":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    ready_reply = httpx.get(f"{gateway.url}/readyz", timeout=10, trust_env=False)
    assert ready_reply.status_code == 200


def test_a_slow_or_broken_cache_does_not_fail_the_request(
    cached: Gateway, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, cache = cached.team()[0], cache_of(cached)
    pool = cache._encoder
    assert pool._encoder

    class Slow:
        def encode(self, _: str) -> list[float]:
            time.sleep(0.5)
            return []

    with monkeypatch.context() as patch:
        patch.setattr(pool, "_encoder", Slow())
        patch.setattr(cache, "_timeout", 0.05)
        assert result(ask(cached, key)) == "bypass; reason=cache_timeout"

    async def drop(db: Any) -> None:
        await db.execute(text("ALTER TABLE cache_entries RENAME TO gone"))

    cached._query(drop)
    assert result(ask(cached, key)) == "bypass; reason=cache_unavailable"
    assert len(upstream.requests) == 2


# Upkeep


def test_counts_and_clean_up(cached: Gateway) -> None:
    key = cached.team()[0]
    fill(cached, key)
    ask(cached, key, PARAPHRASE)
    ask(cached, key, "What is my balance?")
    cache = cache_of(cached)

    def counted() -> dict[tuple[str, str], int]:
        return {(r.result, r.reason): r.count for r in cached.rows(CacheCount)}

    expected = {("miss", "no_match"): 1, ("hit", ""): 1, ("bypass", "transaction"): 1}
    deadline = time.monotonic() + 15
    while counted() != expected:
        assert time.monotonic() < deadline, counted()
        time.sleep(0.1)

    def purge(moment: datetime, share: int) -> None:
        async def run() -> None:
            engine = create_async_engine(cached.database)
            other = SemanticCache(engine, cache._encoder, GatewaySettings(), clock=lambda: moment)
            other._max_entries = share
            await other.purge()
            await engine.dispose()

        asyncio.run(run())

    ask(cached, key, "What is gravity?")
    newest = stored(cached, 2)[-1].question
    purge(datetime.now(UTC), 1)
    assert [row.question for row in stored(cached, 1)] == [newest]
    purge(datetime.now(UTC) + timedelta(days=1), 1)
    assert cached.rows(CacheEntry) == []


def test_stored_text_is_only_the_question_and_answer(cached: Gateway) -> None:
    key = cached.team()[0]
    system = {"role": "system", "content": "canary-instructions"}
    cached.post(key, messages=[system, {"role": "user", "content": QUESTION}])
    row = stored(cached)[0]._asdict()
    assert row["question"] == QUESTION and isinstance(row["team_id"], uuid.UUID)
    assert "canary" not in json.dumps(row, default=str)
