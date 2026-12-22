"""Shadow traffic: opt-in, sampled, bounded, separately budgeted, never in the production path.

The integration tests run on the fixture providers, or on the scripted upstream where what the
candidate received must be seen. Teams, texts and amounts are made up.
"""

import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from apps.gateway.directory import ShadowPlan, TeamContext
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.providers.types import Completion
from apps.gateway.shadow import Production, ReadOnlyHealth, Shadow, ineligible
from shared.catalog import load_catalog
from shared.config import GatewaySettings
from shared.models import ShadowConfig, ShadowResult, Team, UsageEntry
from shared.shadow import cosine, paired
from shared.teams import TeamConfig, TeamKind
from tests.conftest import Gateway, Upstream, answer
from tests.platforms import Platform, bearer, eventually

PRODUCTION = "openai/gpt-oss-20b"
CANDIDATE = "gemini-3.5-flash-lite"
CATALOG = load_catalog()


def context(kind: TeamKind = TeamKind.STANDARD, team_id: uuid.UUID | None = None) -> TeamContext:
    team_id = team_id or uuid.uuid4()
    return TeamContext(
        team_id=team_id,
        team_name="t",
        team_kind=kind,
        key_id=uuid.uuid4(),
        key_prefix="tk",
        config_version=1,
        config=TeamConfig(),
        valid_until=None,
    )


def chat(**body: Any) -> SafeChatRequest:
    return SafeChatRequest.model_validate(
        {"model": PRODUCTION, "messages": [{"role": "user", "content": "hello"}]} | body
    )


def production(model: str = PRODUCTION, text: str = "Hello there.") -> Production:
    spec = CATALOG.find(model)
    assert spec is not None
    completion = Completion(content=text, refusal=None, finish_reason="stop", usage=None)
    return Production("req_" + "1" * 32, spec, completion, 120, False)


class Directory:
    def __init__(self, plan: ShadowPlan | None) -> None:
        self.plan = plan

    def shadow_now(self, team_id: uuid.UUID) -> ShadowPlan | None:
        return self.plan


class Counters:
    def __init__(self) -> None:
        self.seen: dict[str, int] = {}

    def add(self, **counts: int) -> None:
        for name, count in counts.items():
            self.seen[name] = self.seen.get(name, 0) + count


def offline(size: int = 2, rate: float = 1.0, sample: float = 0.0) -> tuple[Shadow, Counters]:
    plan = ShadowPlan(CANDIDATE, rate, context(TeamKind.SHADOW))
    counters = Counters()
    shadow = Shadow(
        GatewaySettings(
            database_url="postgresql+asyncpg://nobody@127.0.0.1:1/none",
            redis_url="redis://127.0.0.1:1/0",
            port=8000,
            shadow_queue_size=size,
        ),
        catalog=CATALOG,
        directory=Directory(plan),  # type: ignore[arg-type]
        providers={},
        health=None,  # type: ignore[arg-type]
        billing=None,  # type: ignore[arg-type]
        encoder=None,  # type: ignore[arg-type]
        engine=None,  # type: ignore[arg-type]
        counters=counters,
        sample=lambda: sample,
    )
    return shadow, counters


# The queue, offline


async def test_offer_never_waits_and_a_full_queue_drops() -> None:
    shadow, counters = offline(size=2)
    team = context()
    started = time.perf_counter()
    for _ in range(5):
        shadow.offer(team, chat(), production(), cached=False, chaos=False)
    took = time.perf_counter() - started
    # Nothing takes the copies off the queue here, so it fills and the rest are dropped at once.
    assert shadow.counts == {"queued": 2, "dropped_queue_full": 3}
    assert counters.seen == {"shadow_queued": 2, "shadow_dropped_queue_full": 3}
    assert took < 0.05, f"offer must not wait, took {took * 1000:.1f} ms for five"


async def test_what_is_never_copied() -> None:
    shadow, _ = offline()
    team = context()
    tool = {"type": "function", "function": {"name": "refund", "parameters": {"type": "object"}}}
    shadow.offer(team, chat(), production(), cached=True, chaos=False)
    shadow.offer(team, chat(), production(), cached=False, chaos=True)
    shadow.offer(team, chat(tools=[tool]), production(), cached=False, chaos=False)
    shadow.offer(team, chat(), production(model=CANDIDATE), cached=False, chaos=False)
    shadow.offer(team, chat(), production(text=""), cached=False, chaos=False)
    for kind in (TeamKind.EVAL_RUN, TeamKind.EVALUATOR, TeamKind.SHADOW):
        shadow.offer(context(kind), chat(), production(), cached=False, chaos=False)
    assert shadow.counts == {
        "skipped_cache_hit": 1,
        "skipped_chaos": 1,
        "skipped_tools": 1,
        "skipped_same_model": 1,
        "skipped_no_text": 1,
    }, "and other kinds of team are not even counted"


async def test_sampling_and_opting_in() -> None:
    shadow, _ = offline(rate=0.25, sample=0.30)
    shadow.offer(context(), chat(), production(), cached=False, chaos=False)
    assert shadow.counts == {}, "0.30 is outside a 25% sample"
    shadow, _ = offline(rate=0.25, sample=0.20)
    shadow.offer(context(), chat(), production(), cached=False, chaos=False)
    assert shadow.counts == {"queued": 1}
    shadow, _ = offline()
    shadow._directory = Directory(None)  # type: ignore[assignment]
    shadow.offer(context(), chat(), production(), cached=False, chaos=False)
    assert shadow.counts == {}, "a team that has not opted in is never copied"


def test_eligibility_reasons() -> None:
    plan = ShadowPlan(CANDIDATE, 1.0, context(TeamKind.SHADOW))
    assert ineligible(chat(), plan, production()) is None
    refused = Completion(content=None, refusal="No.", finish_reason="stop", usage=None)
    spec = CATALOG.find(PRODUCTION)
    assert spec is not None
    said = Production("req_" + "2" * 32, spec, refused, 5, False)
    assert ineligible(chat(), plan, said) is None, "a refusal is an answer to compare"


class Breaker:
    def __init__(self, permit: Any) -> None:
        self.permit, self.calls = permit, list[str]()

    async def acquire(self, model: Any) -> Any:
        self.calls.append("acquire")
        return self.permit

    async def released(self, model: Any, permit: Any) -> None:
        self.calls.append("released")

    async def failed(self, model: Any, permit: Any) -> None:
        self.calls.append("failed")

    async def succeeded(self, model: Any, permit: Any) -> None:
        self.calls.append("succeeded")

    def note_first_token(self, model: Any, ms: float) -> None:
        self.calls.append("ttft")


async def test_shadow_calls_never_change_a_breaker() -> None:
    from apps.gateway.health import Permit

    spec = CATALOG.find(CANDIDATE)
    closed = Breaker(Permit(allowed=True))
    health = ReadOnlyHealth(closed)  # type: ignore[arg-type]
    permit = await health.acquire(spec)  # type: ignore[arg-type]
    assert permit.allowed
    await health.failed(spec, permit)  # type: ignore[arg-type]
    await health.succeeded(spec, permit)  # type: ignore[arg-type]
    await health.released(spec, permit)  # type: ignore[arg-type]
    health.note_first_token(spec, 10)  # type: ignore[arg-type]
    assert closed.calls == ["acquire"]
    probing = Breaker(Permit(allowed=True, probe="token"))
    permit = await ReadOnlyHealth(probing).acquire(spec)  # type: ignore[arg-type]
    assert not permit.allowed, "the probe is left to production traffic"
    assert probing.calls == ["acquire", "released"]


def test_paired_differences() -> None:
    assert paired([]) is None
    one = paired([5.0])
    assert one is not None and one.mean == 5 and one.low == float("-inf")
    found = paired([1.0, 2.0, 3.0, 4.0, 5.0])
    assert found is not None
    # mean 3, sample SD 1.5811, so 1.96 * 1.5811 / sqrt(5) = 1.3859
    assert found.mean == 3 and found.median == 3
    assert round(found.low, 3) == 1.614 and round(found.high, 3) == 4.386
    assert cosine([1.0, 0.0], [0.0, 1.0]) == 0 and cosine([0.6, 0.8], [0.6, 0.8]) == 1


# Through the gateway, on the scripted upstream


def opt_in(gateway: Gateway, budget: str = "10", rate: float = 1.0) -> uuid.UUID:
    """The newest team gets shadow traffic, as the control API would set it up."""

    async def work(db: Any) -> uuid.UUID:
        team_id = (await db.execute(select(Team.id).order_by(Team.created_at.desc()))).scalar()
        limits = TeamConfig(
            rpm=0, monthly_budget_inr=Decimal(budget), allowed_models=[CANDIDATE]
        ).model_dump()
        row = insert(Team).values(name="s", kind="shadow", owner_team_id=team_id, **limits)
        shadow_id = (await db.execute(row.returning(Team.id))).scalar_one()
        config = {
            "team_id": team_id,
            "shadow_team_id": shadow_id,
            "model": CANDIDATE,
            "sample_rate": rate,
            "enabled": True,
            "updated_by": "test",
        }
        await db.execute(insert(ShadowConfig).values(config))
        return uuid.UUID(str(team_id))

    found: uuid.UUID = gateway._query(work)
    return found


def results(gateway: Gateway, count: int, limit: float = 15) -> list[Any]:
    deadline = time.monotonic() + limit
    while True:
        rows = gateway.rows(ShadowResult)
        if len(rows) >= count:
            return rows
        assert time.monotonic() < deadline, f"{len(rows)} shadow results, wanted {count}"
        time.sleep(0.05)


@pytest.mark.integration
def test_the_candidate_gets_the_redacted_request_after_the_answer(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    gateway = start(TOMATO_CACHE_ENABLED="false")
    (key,) = gateway.team(cache_enabled=False, allowed_models=[PRODUCTION])
    team_id = opt_in(gateway)
    upstream.reply = answer("Paris is the capital of France.")
    first = gateway.post(key)  # starts loading the plan; not copied
    assert first.status_code == 200, first.text
    time.sleep(0.5)
    upstream.requests.clear()
    question = "My email is asha.k@example.com. What is the capital of France?"
    reply = gateway.post(key, messages=[{"role": "user", "content": question}], max_tokens=64)
    assert reply.status_code == 200, reply.text
    assert reply.json()["choices"][0]["message"]["content"] == "Paris is the capital of France."
    assert reply.headers["x-tomato-provider"] == "groq", "production is never replaced"
    (row,) = results(gateway, 1)
    sent, copied = upstream.requests
    assert sent["model"] == PRODUCTION and copied["model"] == CANDIDATE
    assert copied["messages"] == sent["messages"], "the same redacted text"
    assert "asha.k@example.com" not in str(copied)
    assert "tools" not in copied and not copied.get("stream")
    assert row.status == "answered" and row.shadow_model == CANDIDATE
    assert row.production_model == PRODUCTION and row.request_id == reply.headers["x-request-id"]
    assert row.similarity is not None and row.similarity > 0.99, "the same text both times"
    assert row.production_chars == row.shadow_chars == len("Paris is the capital of France.")
    # Both calls are in the ledger, each on its own team.
    entries = gateway.entries("reserved", "settled", "reserved", "settled", "reserved", "settled")
    shadows = [e for e in entries if e.request_id == row.shadow_request_id]
    assert {e.team_id for e in shadows} == {row.shadow_team_id} != {uuid.UUID(str(team_id))}
    assert all(e.model == CANDIDATE for e in shadows)


@pytest.mark.integration
def test_a_slow_candidate_never_holds_up_production(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    gateway = start(TOMATO_SHADOW_QUEUE_SIZE="1", TOMATO_SHADOW_WORKERS="1")
    (key,) = gateway.team(cache_enabled=False, allowed_models=[PRODUCTION])
    opt_in(gateway)
    upstream.reply = answer("Fine.")
    assert gateway.post(key).status_code == 200
    time.sleep(0.5)
    # From here, every call to the candidate waits until the test lets it go.
    upstream.gate, upstream.gate_model = threading.Event(), CANDIDATE
    try:
        took = []
        for n in range(4):
            started = time.perf_counter()
            done = gateway.post(key, messages=[{"role": "user", "content": f"question {n}"}])
            took.append(time.perf_counter() - started)
            assert done.status_code == 200 and done.headers["x-tomato-provider"] == "groq"
        assert max(took) < 3, took
        # One copy is with the worker, one waits in the queue, and the other two were dropped.
        counts = gateway.app.state.shadow.counts
        assert (counts["queued"], counts["dropped_queue_full"]) == (2, 2), counts
        assert gateway.rows(ShadowResult) == []
    finally:
        upstream.gate.set()
    assert {row.status for row in results(gateway, 2)} == {"answered"}


@pytest.mark.integration
def test_the_shadow_budget_stops_shadow_calls_only(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    gateway = start()
    (key,) = gateway.team(cache_enabled=False, allowed_models=[PRODUCTION])
    opt_in(gateway, budget="0")
    upstream.reply = answer("Fine.")
    assert gateway.post(key).status_code == 200
    time.sleep(0.5)
    calls = len(upstream.requests)
    reply = gateway.post(key, messages=[{"role": "user", "content": "another question"}])
    assert reply.status_code == 200
    (row,) = results(gateway, 1)
    assert row.status == "over_budget" and row.error_code == "budget_exceeded"
    assert row.shadow_ms is None and row.similarity is None
    assert len(upstream.requests) == calls + 1, "the candidate was never called"


@pytest.mark.integration
def test_a_streamed_answer_is_copied_once_it_has_ended(
    start: Callable[..., Gateway], upstream: Upstream
) -> None:
    gateway = start()
    (key,) = gateway.team(cache_enabled=False, allowed_models=[PRODUCTION])
    opt_in(gateway)
    upstream.reply = answer("Fine.")
    assert gateway.post(key).status_code == 200
    time.sleep(0.5)
    upstream.stream(
        {"choices": [{"delta": {"content": "Fine"}}]},
        {"choices": [{"delta": {"content": "."}, "finish_reason": "stop"}]},
        "data: [DONE]\n\n",
    )
    streaming, whole = upstream.reply, answer("Fine.")
    upstream.reply = lambda: streaming() if upstream.requests[-1].get("stream") else whole()
    streamed = gateway.post(key, stream=True)
    assert streamed.status_code == 200 and "Fine" in streamed.text
    (row,) = results(gateway, 1)
    assert row.streamed and row.status == "answered" and row.production_chars == len("Fine.")
    assert not upstream.requests[-1].get("stream")


# Settings and the report, through the control API


@pytest.mark.integration
async def test_settings_are_audited_and_need_a_catalog_model(platform: Platform) -> None:
    url, _ = await platform.team()
    shadow = f"{url}/shadow"
    assert (await platform.admin.get(shadow)).status_code == 404
    body = {"model": CANDIDATE, "sample_rate": 0.5, "monthly_budget_inr": "25"}
    assert (await platform.admin.put(shadow, json=body | {"model": "gpt-9"})).status_code == 422
    assert (await platform.admin.put(shadow, json=body | {"sample_rate": 0})).status_code == 422
    assert (await platform.public.put(shadow, json=body)).status_code == 401
    made = await platform.admin.put(shadow, json=body)
    assert made.status_code == 200, made.text
    seen = made.json()
    assert seen["enabled"] and Decimal(seen["monthly_budget_inr"]) == 25
    assert Decimal(seen["spent_this_month_inr"]) == 0
    again = await platform.admin.put(shadow, json=body | {"monthly_budget_inr": "40"})
    assert again.json()["shadow_team_id"] == seen["shadow_team_id"], "one shadow team per team"
    assert Decimal(again.json()["monthly_budget_inr"]) == 40
    stopped = await platform.admin.delete(shadow)
    assert stopped.status_code == 200 and not stopped.json()["enabled"]
    # The shadow team is not listed with the standard ones, and cannot have keys.
    listed = (await platform.admin.get("/api/admin/teams")).json()
    assert seen["shadow_team_id"] not in str(listed)
    own = f"/api/admin/teams/{seen['shadow_team_id']}/shadow"
    assert (await platform.admin.put(own, json=body)).status_code == 422
    actions = await platform.sql(
        "SELECT string_agg(action, ',' ORDER BY id) FROM audit_log WHERE team_id = $1",
        uuid.UUID(url.rsplit("/", 1)[1]),
    )
    assert "shadow.configured,shadow.configured,shadow.stopped" in actions


@pytest.mark.integration
async def test_the_report_on_a_known_dataset(platform: Platform) -> None:
    url, _ = await platform.team()
    team_id = uuid.UUID(url.rsplit("/", 1)[1])
    body = {"model": CANDIDATE, "sample_rate": 1, "monthly_budget_inr": "25"}
    made = (await platform.admin.put(f"{url}/shadow", json=body)).json()
    shadow_id = uuid.UUID(made["shadow_team_id"])
    rows, entries = [], []
    for n in range(10):
        production_id, shadow_request = f"req_{n:032d}", f"req_{n + 100:032d}"
        rows.append(
            {
                "team_id": team_id,
                "shadow_team_id": shadow_id,
                "request_id": production_id,
                "shadow_request_id": shadow_request,
                "provider_mode": "fixture",
                "production_model": PRODUCTION,
                "shadow_model": CANDIDATE,
                "status": "answered" if n < 8 else "failed",
                "streamed": False,
                "production_ms": 100 + 10 * n,
                "shadow_ms": 150 + 10 * n if n < 8 else None,
                "similarity": 0.9 if n < 6 else 0.5 if n < 8 else None,
                "schema_asked": n < 4,
                "production_valid": True if n < 4 else None,
                "shadow_valid": (n < 3) if n < 4 else None,
                "production_refusal": False,
                "shadow_refusal": (n == 7) if n < 8 else None,
                "shadow_finish_reason": ("length" if n == 6 else "stop") if n < 8 else None,
                "production_chars": 100,
                "shadow_chars": 50 if n < 8 else None,
            }
        )
        common = {
            "key_id": uuid.uuid4(),
            "attempt": 1,
            "provider_mode": "fixture",
            "period": time_period(),
            "at": datetime.now(UTC),
            "entry": "settled",
            "hold_inr": Decimal(0),
            "hold_tokens": 0,
            "spend_tokens": 10,
        }
        entries.append(
            common
            | {
                "team_id": team_id,
                "request_id": production_id,
                "provider": "groq",
                "model": PRODUCTION,
                "attempt_id": uuid.uuid4(),
                "spend_inr": Decimal("0.02"),
            }
        )
        if n < 8:
            entries.append(
                common
                | {
                    "key_id": uuid.uuid4(),
                    "team_id": shadow_id,
                    "request_id": shadow_request,
                    "provider": "gemini",
                    "model": CANDIDATE,
                    "attempt_id": uuid.uuid4(),
                    "spend_inr": Decimal("0.01"),
                }
            )
    engine = create_async_engine(platform.database)
    async with engine.begin() as db:
        await db.execute(insert(ShadowResult), rows)
        await db.execute(insert(UsageEntry), entries)
    await engine.dispose()

    reply = await platform.admin.get(f"{url}/shadow/report")
    assert reply.status_code == 200, reply.text
    seen = reply.json()
    (group,) = seen["groups"]
    assert group["statuses"] == {"answered": 8, "failed": 2}
    assert group["latency_ms"]["mean"] == 50 and group["latency_ms"]["low"] == 50
    assert group["production_ms"]["p50"] == 135 and group["shadow_ms"]["count"] == 8
    assert Decimal(group["production_inr"]) == Decimal("0.16")
    assert Decimal(group["shadow_inr"]) == Decimal("0.08")
    assert round(group["cost_inr"]["mean"], 6) == -0.01
    quality = group["quality"]
    assert quality["pairs_scored"] == 8 and round(quality["similarity_mean"], 3) == 0.8
    assert quality["close_share"] == 0.75 and quality["similarity_p10"] == 0.5
    assert (quality["shadow_refusals"], quality["shadow_cut_off"]) == (1, 1)
    assert (quality["schema_pairs"], quality["production_valid"], quality["shadow_valid"]) == (
        4,
        4,
        3,
    )
    assert quality["length_ratio_median"] == 0.5
    assert Decimal(seen["shadow_spend_inr"]) == Decimal("0.08")
    assert seen["settings"]["model"] == CANDIDATE
    text = reply.text
    for word in ("content", "messages", "prompt"):
        assert f'"{word}"' not in text


@pytest.mark.integration
async def test_a_settings_change_reaches_the_gateway(platform: Platform) -> None:
    url, issued = await platform.team()
    team_id = uuid.UUID(url.rsplit("/", 1)[1])
    body = {"model": CANDIDATE, "sample_rate": 1, "monthly_budget_inr": "25"}
    assert (await platform.admin.put(f"{url}/shadow", json=body)).status_code == 200

    async def plan() -> ShadowPlan | None:
        return platform.directory.shadow_now(team_id)

    async def loaded() -> bool:
        return await plan() is not None

    await eventually(loaded, 10)
    found = await plan()
    assert found is not None and found.model == CANDIDATE and found.sample_rate == 1
    assert found.team.team_kind is TeamKind.SHADOW and found.team.owner_team_id == team_id
    assert found.team.config.monthly_budget_inr == 25
    assert (await platform.admin.delete(f"{url}/shadow")).status_code == 200

    async def gone() -> bool:
        return await plan() is None and team_id not in platform.directory._loading

    await eventually(gone, 10)
    asked = await platform.gateway.post(
        "/v1/chat/completions",
        json={"model": PRODUCTION, "messages": [{"role": "user", "content": "hello"}]},
        headers=bearer(issued["api_key"]),
    )
    assert asked.status_code == 200


def time_period() -> Any:
    return datetime.now(UTC).date().replace(day=1)
