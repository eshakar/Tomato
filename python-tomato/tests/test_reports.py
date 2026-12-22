"""The figures made from traces, checked against a small dataset whose answers are known."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.app import create_app
from shared.catalog import load_catalog
from shared.config import ControlSettings
from shared.models import RequestTrace, Team, UsageEntry
from shared.teams import TeamConfig
from shared.traces import GROUP

pytestmark = pytest.mark.integration
NOON = datetime(2026, 6, 10, 12, tzinfo=UTC)
A, B = uuid.uuid4(), uuid.uuid4()
DAY = {"from": "2026-06-10T00:00:00Z", "to": "2026-06-11T00:00:00Z"}
RUN = uuid.uuid4()


def trace(number: int, **changes: Any) -> dict[str, Any]:
    attempt = {
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
        "outcome": "ok",
        "duration_ms": 50,
    }
    return {
        "request_id": f"req_{number:032x}",
        "started_at": NOON + timedelta(minutes=number),
        "provider_mode": "fixture",
        "team_id": A,
        "key_id": None,
        "key_prefix": "tmt_a",
        "status": 200,
        "outcome": "ok",
        "error_code": None,
        "streamed": False,
        "first_token_ms": None,
        "total_ms": number * 10,
        "requested_model": "auto",
        "strategy": "cheapest",
        "chaos": None,
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
        "prompt_version": None,
        "fallback": False,
        "repair": "none",
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_inr": Decimal("0.5"),
        "billing": "settled",
        "cache_result": "miss",
        "cache_reason": "no_match",
        "cache_similarity": None,
        "shared_rate_limit": True,
        "redactions": {},
        "agent_run_id": None,
        "agent_step": None,
        "decision": {},
        "attempts": [attempt],
    } | changes


def tried(*outcomes: str, model: str = "openai/gpt-oss-20b") -> list[dict[str, Any]]:
    return [
        {"provider": "groq", "model": model, "outcome": outcome, "duration_ms": 7}
        for outcome in outcomes
    ]


# 20 answers of 10 to 200 ms, two of them from the cache, then one of every other ending.
TRACES = [
    *[trace(n) for n in range(1, 19)],
    *[trace(n, cache_result="hit", cache_reason=None, attempts=[]) for n in (19, 20)],
    trace(21, status=503, outcome="failed", error_code="all_providers_unavailable", model=None,
          total_ms=9000, attempts=tried("unavailable", "timeout")),
    trace(22, status=200, outcome="failed", error_code="provider_unavailable", streamed=True,
          first_token_ms=5, attempts=tried("connection")),
    trace(23, status=429, outcome="refused", error_code="rate_limit_exceeded", cache_result=None,
          attempts=[]),
    trace(24, status=499, outcome="cancelled", attempts=tried("cancelled")),
    trace(25, team_id=B, streamed=True, first_token_ms=80, total_ms=500, fallback=True,
          agent_run_id=RUN, agent_step=1, provider="gemini", model="gemini-3.8-flash",
          attempts=tried("chaos") + tried("ok", model="gemini-3.8-flash")),
    trace(26, team_id=B, repair="succeeded", total_ms=300,
          attempts=tried("invalid_output", "ok")),
    trace(27, team_id=None, key_prefix=None, status=401, outcome="refused",
          error_code="invalid_api_key", cache_result=None, attempts=[]),
    # Never counted: another provider mode, and the first moment after the range.
    trace(28, provider_mode="real", total_ms=99_999),
    trace(29, started_at=datetime(2026, 6, 11, tzinfo=UTC), total_ms=99_999),
]  # fmt: skip


def entry(team: uuid.UUID, spend: str, kind: str = "settled", **changes: Any) -> dict[str, Any]:
    return {
        "team_id": team,
        "key_id": uuid.uuid4(),
        "request_id": "req_" + "0" * 31 + "1",
        "attempt": 1,
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
        "provider_mode": "fixture",
        "period": NOON.date().replace(day=1),
        "at": NOON,
        "entry": kind,
        "attempt_id": uuid.uuid4(),
        "hold_inr": Decimal(0),
        "hold_tokens": 0,
        "spend_inr": Decimal(spend),
        "spend_tokens": 100,
    } | changes


@pytest.fixture
async def admin(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[httpx.AsyncClient]:
    stream = f"test:{uuid.uuid4().hex}"
    for name, value in {
        "TOMATO_DATABASE_URL": migrated_database,
        "TOMATO_REDIS_URL": redis_url,
        "TOMATO_PORT": "8000",
        "TOMATO_ADMIN_TOKEN": "a" * 32,
        "TOMATO_TRACE_STREAM": stream,
    }.items():
        monkeypatch.setenv(name, value)
    engine = create_async_engine(migrated_database)
    async with engine.begin() as db:
        config = TeamConfig().model_dump()
        teams = [{"id": t, "name": n, "kind": "standard"} | config for t, n in ((A, "a"), (B, "b"))]
        await db.execute(insert(Team), teams)
        await db.execute(insert(RequestTrace), TRACES)
        entries = [
            entry(A, "0", "reserved", hold_inr=Decimal(9)),
            entry(A, "1.5"),
            entry(A, "2.5", "estimated", request_id="req_other"),
            entry(B, "7"),
            entry(B, "100", provider_mode="real"),
            entry(B, "100", at=NOON - timedelta(days=1)),
        ]
        await db.execute(insert(UsageEntry), entries)
    await engine.dispose()
    app = create_app(ControlSettings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://test/api/admin",
            headers={"Authorization": "Bearer " + "a" * 32},
        ) as client,
    ):
        client.stream_name = stream  # type: ignore[attr-defined]
        yield client


async def get(admin: httpx.AsyncClient, path: str, **params: Any) -> Any:
    reply = await admin.get(path, params=DAY | params)
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    return reply.json()


async def test_the_summary_of_a_known_dataset(admin: httpx.AsyncClient) -> None:
    seen = await get(admin, "/metrics/summary")
    counts = {name: seen[name] for name in ("requests", "ok", "failed", "refused", "cancelled")}
    assert counts == {"requests": 27, "ok": 22, "failed": 2, "refused": 2, "cancelled": 1}
    assert seen["error_rate"] == pytest.approx(2 / 24)
    assert seen["error_rate_basis"].startswith("failed / (ok + failed)")
    assert seen["error_codes"] == {
        "all_providers_unavailable": 1,
        "invalid_api_key": 1,
        "provider_unavailable": 1,
        "rate_limit_exceeded": 1,
    }
    # Sorted: 10, 20 .. 200, 300, 500. The middle is between 110 and 120.
    assert seen["total_ms"] == {"count": 22, "p50": 115, "p95": pytest.approx(295)}
    assert seen["uncached_total_ms"]["count"] == 20
    assert seen["first_token_ms"] == {"count": 1, "p50": 80, "p95": 80}
    assert (seen["cache_hits"], seen["cache_misses"]) == (2, 23)
    assert seen["cache_hit_rate"] == pytest.approx(2 / 25)
    assert (seen["fallbacks"], seen["repairs"]) == (1, 1)


async def test_filters_by_team_and_date(admin: httpx.AsyncClient) -> None:
    team = await get(admin, "/metrics/summary", team_id=B)
    assert (team["requests"], team["total_ms"]["p50"]) == (2, 400)
    later = {"from": "2026-06-10T12:26:00Z", "to": "2026-06-10T12:27:00Z"}
    assert (await get(admin, "/metrics/summary", **later))["requests"] == 1
    empty = await get(admin, "/metrics/summary", **{"from": "2026-06-09T00:00:00Z",
                                                   "to": "2026-06-10T00:00:00Z"})  # fmt: skip
    assert empty["requests"] == 0
    assert empty["error_rate"] is None and empty["cache_hit_rate"] is None, "unknown is not zero"
    assert empty["total_ms"] == {"count": 0, "p50": None, "p95": None}
    now = (await admin.get("/metrics/summary")).json()
    span = datetime.fromisoformat(now["end"]) - datetime.fromisoformat(now["start"])
    assert span == timedelta(days=1)


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"team_id": str(uuid.uuid4())}, 404),
        ({"from": "2026-06-11T00:00:00Z"}, 422),
        ({"from": "2026-01-01T00:00:00Z"}, 422),
        ({"from": "2026-06-10T00:00:00"}, 422),
        ({"from": "0001-01-01T00:00:00Z", "to": "0001-01-01T01:00:00Z"}, 200),
        ({"to": "0001-01-01T01:00:00Z", "from": None}, 422),
    ],
)
async def test_bad_filters_are_refused(
    admin: httpx.AsyncClient, params: dict[str, Any], status: int
) -> None:
    query = {k: v for k, v in (DAY | params).items() if v is not None}
    for path in ("/traces", "/metrics/summary", "/metrics/providers", "/metrics/spend"):
        assert (await admin.get(path, params=query)).status_code == status, path


async def test_pages_cover_every_trace_once(admin: httpx.AsyncClient) -> None:
    seen, cursor, pages = [], None, 0
    while True:
        page = await get(admin, "/traces", limit=10, **({"cursor": cursor} if cursor else {}))
        seen += [item["request_id"] for item in page["items"]]
        pages += 1
        if (cursor := page["next_cursor"]) is None:
            break
    assert (pages, seen) == (3, [f"req_{n:032x}" for n in range(27, 0, -1)])
    for bad in ("x", "1", "1-2-3", "9" * 40 + "-1", f"1-{2**63}"):
        assert (await admin.get("/traces", params=DAY | {"cursor": bad})).status_code == 422


@pytest.mark.parametrize(
    ("params", "numbers"),
    [
        ({"outcome": "failed"}, [22, 21]),
        ({"error_code": "rate_limit_exceeded"}, [23]),
        ({"provider": "gemini"}, [25]),
        ({"model": "gemini-3.8-flash"}, [25]),
        ({"cache_result": "hit"}, [20, 19]),
        ({"fallback": "true"}, [25]),
        ({"agent_run_id": str(RUN)}, [25]),
        ({"team_id": str(B)}, [26, 25]),
    ],
)
async def test_the_list_can_be_narrowed(
    admin: httpx.AsyncClient, params: dict[str, str], numbers: list[int]
) -> None:
    items = (await get(admin, "/traces", **params))["items"]
    assert [int(item["request_id"][4:], 16) for item in items] == numbers


async def test_the_detail_shows_what_the_ledger_says_now(admin: httpx.AsyncClient) -> None:
    detail = await get(admin, f"/traces/req_{1:032x}")
    assert detail["billing"] == "settled" and detail["attempts"][0]["outcome"] == "ok"
    lines = [(line["entry"], Decimal(line["spend_inr"])) for line in detail["ledger"]]
    assert lines[:2] == [("reserved", 0), ("settled", Decimal("1.5"))]
    assert Decimal(detail["ledger_inr"]) == sum(amount for _, amount in lines)
    assert (await admin.get("/traces/req_unknown")).status_code == 404


async def test_the_series_fills_quiet_periods(admin: httpx.AsyncClient) -> None:
    seen = await get(admin, "/metrics/series", bucket_seconds=3600)
    assert seen["bucket_seconds"] == 3600
    # Aligned to the billing time zone, which is 5:30 ahead of UTC, so 23:30 the day before.
    first, last = seen["buckets"][0], seen["buckets"][-1]
    assert (len(seen["buckets"]), first["at"]) == (25, "2026-06-09T23:30:00Z")
    assert last["at"] == "2026-06-10T23:30:00Z"
    busy = {b["at"][11:16]: b for b in seen["buckets"] if b["requests"]}
    assert {at: b["requests"] for at, b in busy.items()} == {"11:30": 27}
    assert first["total_ms"] == {"count": 0, "p50": None, "p95": None}
    assert (await get(admin, "/metrics/series"))["bucket_seconds"] == 900
    short = {**DAY, "from": "2026-04-01T00:00:00Z", "bucket_seconds": "60"}
    assert (await admin.get("/metrics/series", params=short)).status_code == 422


async def test_provider_health(admin: httpx.AsyncClient, redis_url: str) -> None:
    redis: Redis = Redis.from_url(redis_url, decode_responses=True)
    key = "tomato:health:fixture:breaker:groq:openai/gpt-oss-20b"
    try:
        await redis.hset(key, "opened_at", str(int(NOON.timestamp() * 1000)))
        seen = await get(admin, "/metrics/providers")
        models = {view["model"]: view for view in seen["models"]}
        assert list(models) == [model.id for model in load_catalog().models]
        oss20 = models["openai/gpt-oss-20b"]
        assert (oss20["breaker"], oss20["opened_at"]) == ("open", "2026-06-10T12:00:00Z")
        # 18 plain answers and both halves of the repair worked. Three calls failed.
        assert (oss20["calls"], oss20["ok"], oss20["failed"]) == (24, 20, 3)
        assert oss20["failures"] == {"connection": 1, "timeout": 1, "unavailable": 1}
        assert oss20["error_rate"] == pytest.approx(3 / 23)
        assert (oss20["duration_ms"]["count"], oss20["duration_ms"]["p50"]) == (20, 50)
        flash = models["gemini-3.8-flash"]
        assert (flash["breaker"], flash["calls"], flash["failed"]) == ("closed", 1, 0)
    finally:
        await redis.delete(key)
        await redis.aclose()


async def test_spending_comes_from_the_ledger(admin: httpx.AsyncClient) -> None:
    seen = await get(admin, "/metrics/spend")
    rows = [(t["team_name"], Decimal(t["spend_inr"]), t["calls"]) for t in seen["teams"]]
    assert rows == [("b", Decimal(7), 1), ("a", Decimal(4), 2)], (
        "ranked, without the 0.5 that each trace claims"
    )
    assert Decimal(seen["total_inr"]) == 11
    assert Decimal(seen["teams"][1]["estimated_inr"]) == Decimal("2.5")
    top = await get(admin, "/metrics/spend", limit=1)
    assert (len(top["teams"]), Decimal(top["total_inr"])) == (1, Decimal(11))
    only = await get(admin, "/metrics/spend", team_id=A)
    assert [t["team_name"] for t in only["teams"]] == ["a"] and Decimal(only["total_inr"]) == 4


async def test_pipeline_health_names_the_problem(admin: httpx.AsyncClient, redis_url: str) -> None:
    stream: str = admin.stream_name  # type: ignore[attr-defined]
    redis: Redis = Redis.from_url(redis_url, decode_responses=True)

    async def report(name: str, age: float = 0, **state: Any) -> None:
        seen_at = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
        body = {"seen_at": seen_at, "expires_in": 15} | state
        await redis.hset(f"{stream}:instances", name, json.dumps(body))

    async def health() -> Any:
        return (await admin.get("/traces/health")).json()

    try:
        assert (await health())["problems"] == ["no_gateway_reporting", "no_worker_running"]
        gateway: dict[str, Any] = {"role": "gateway", "buffered": 0}
        await report("g", **gateway, transport="ok", rate_limit_store="ok")
        await report("w", role="worker", database="ok")
        await report("dead", age=60, role="worker", database="unavailable")
        assert await health() | {"pipeline": None} == {
            "state": "ok",
            "problems": [],
            "pipeline": None,
        }
        await report("g", **gateway, transport="unavailable", rate_limit_store="ok")
        assert (await health())["problems"] == ["trace_transport_unavailable"]
        await report("g", **gateway, transport="ok", rate_limit_store="unavailable")
        assert (await health())["problems"] == ["rate_limit_store_unavailable"]
        await report("g", **gateway, transport="ok", rate_limit_store="ok")

        await redis.xadd(stream, {"event": "{}"}, id="1000-0")  # sent in 1970
        await redis.xadd(stream, {"event": "{}"})
        await redis.xgroup_create(stream, GROUP, id="0")
        await redis.xreadgroup(GROUP, "w", {stream: ">"}, count=1)
        seen = await health()
        assert (seen["state"], seen["problems"]) == ("degraded", ["worker_lagging"])
        assert (seen["pipeline"]["waiting"], seen["pipeline"]["in_progress"]) == (1, 1)

        await redis.delete(stream)
        await redis.set(stream, "not a stream")
        assert await health() == {
            "state": "unavailable",
            "problems": ["trace_transport_unavailable"],
            "pipeline": None,
        }
    finally:
        await redis.aclose()
