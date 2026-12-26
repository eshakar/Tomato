"""A/B experiments: stable assignment, the cache split by variant, feedback, the report, rollback.

Everything runs on the fixture providers. Teams, sessions and amounts are made up.
"""

import asyncio
import json
import os
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from shared.experiments import Split, assign, difference, wilson
from shared.models import RequestFeedback, RequestTrace, UsageEntry
from shared.prompts import TomatoOptions
from shared.traces import TraceEvent
from tests.platforms import Platform, bearer, eventually
from tests.test_prompts import Registry, new_registry, template
from tests.test_reports import entry

SPLIT = Split.model_validate(
    {
        "variants": [
            {"name": "control", "version": 1, "weight": 50},
            {"name": "brief", "version": 2, "weight": 50},
        ]
    }
)
TEAM = uuid.UUID("00000000-0000-4000-8000-000000000001")


# Assignment


def test_a_unit_keeps_its_variant_and_the_split_follows_the_weights() -> None:
    salt = os.urandom(16)
    first = {
        f"session-{n:05d}": assign(SPLIT, salt, TEAM, f"session-{n:05d}") for n in range(20000)
    }
    again = {s: assign(SPLIT, salt, TEAM, s) for s in first}
    assert first == again, "the same unit always gets the same variant"
    shares = Counter(a.variant.name for a in first.values())
    assert abs(shares["control"] / 20000 - 0.5) < 0.015, shares
    uneven = Split.model_validate(
        {
            "variants": [
                {"name": "a", "version": 1, "weight": 90},
                {"name": "b", "version": 2, "weight": 10},
            ]
        }
    )
    b = sum(assign(uneven, salt, TEAM, s).variant.name == "b" for s in first)
    assert abs(b / 20000 - 0.10) < 0.01
    # The same session on another team is another unit.
    other = uuid.UUID("00000000-0000-4000-8000-000000000002")
    moved = sum(assign(SPLIT, salt, other, s).variant != a.variant for s, a in first.items())
    assert 0.45 < moved / 20000 < 0.55


def test_two_experiments_split_the_same_units_independently() -> None:
    one, two = os.urandom(16), os.urandom(16)
    sessions = [f"session-{n:05d}" for n in range(20000)]
    same = sum(
        assign(SPLIT, one, TEAM, s).variant == assign(SPLIT, two, TEAM, s).variant for s in sessions
    )
    assert 0.48 < same / 20000 < 0.52, "no unit is stuck in one arm across experiments"


def test_the_unit_is_a_pseudonym() -> None:
    salt = os.urandom(16)
    team_wide = assign(SPLIT, salt, TEAM, None)
    assert team_wide == assign(SPLIT, salt, TEAM, None), "without a session, the team is the unit"
    chosen = assign(SPLIT, salt, TEAM, "user-42-session")
    assert len(chosen.unit) == 16 and int(chosen.unit, 16) >= 0
    assert chosen.unit != assign(SPLIT, os.urandom(16), TEAM, "user-42-session").unit


@pytest.mark.parametrize(
    ("variants", "problem"),
    [
        ([("a", 1, 50), ("b", 2, 40)], "add up to 100"),
        ([("a", 1, 50), ("a", 2, 50)], "its own name"),
        ([("a", 1, 50), ("b", 1, 50)], "its own prompt version"),
        ([("a", 1, 99)], "at least 2"),
        ([("A", 1, 50), ("b", 2, 50)], "pattern"),
    ],
)
def test_splits_that_are_refused(variants: list[tuple[str, int, int]], problem: str) -> None:
    body = {"variants": [{"name": n, "version": v, "weight": w} for n, v, w in variants]}
    with pytest.raises(ValidationError, match=problem):
        Split.model_validate(body)


@pytest.mark.parametrize("session", ["asha@example.com", "short", "has space in it", "x" * 129])
def test_a_session_must_be_an_opaque_id(session: str) -> None:
    with pytest.raises(ValidationError):
        TomatoOptions(prompt="greeter", session=session)
    with pytest.raises(ValidationError, match="need a prompt"):
        TomatoOptions(session="session-0001")


# Comparing rates


def test_wilson_intervals() -> None:
    half = wilson(5, 10)
    assert half is not None
    assert (round(half.low, 4), round(half.high, 4)) == (0.2366, 0.7634)
    none = wilson(0, 10)
    assert none is not None and none.low == 0 and round(none.high, 4) == 0.2775
    assert wilson(0, 0) is None


def test_the_difference_matches_newcombes_worked_example() -> None:
    # Newcombe (1998), method 10: 56/70 against 48/80 gives 0.2000 (0.0524 to 0.3339).
    found = difference(56, 70, 48, 80)
    assert found is not None
    assert (round(found.rate, 4), round(found.low, 4), round(found.high, 4)) == (
        0.2,
        0.0524,
        0.3339,
    )
    assert difference(1, 2, 0, 0) is None


# Through the platform


class Lab(Registry):
    """A team with the prompt `greeter`: version 1 active, version 2 a candidate."""

    @property
    def experiments(self) -> str:
        return f"{self.url}/experiments"

    async def start(self, status: int = 201, **body: Any) -> dict[str, Any]:
        body = {"name": "brevity", "variants": SPLIT.model_dump()["variants"]} | body
        reply = await self.platform.admin.post(self.experiments, json=body)
        assert reply.status_code == status, reply.text
        return dict(reply.json())

    async def in_session(self, session: str | None, **body: Any) -> httpx.Response:
        options: dict[str, Any] = {"prompt": "greeter"}
        if session:
            options["session"] = session
        reply = await self.ask(tomato=options, **body)
        assert reply.status_code == 200, reply.text
        return reply


def new_session() -> str:
    """For tests that wait for one variant. A fixed session may always get the other one."""
    return f"session-{uuid.uuid4().hex}"


async def new_lab(platform: Platform, *texts: str) -> Lab:
    made = await new_registry(platform)
    lab = Lab(platform, made.team, made.key)
    for text in texts or ("Answer briefly.", "Answer in one sentence."):
        await lab.save(template(text))
    assert (await lab.promote(1, None)).status_code == 200
    return lab


def variant(reply: httpx.Response) -> str | None:
    found: str | None = reply.headers.get("x-tomato-experiment")
    return found


async def stored_trace(platform: Platform, request_id: str) -> TraceEvent:
    """Does what the trace worker does, for one request, and returns its trace."""
    async with Redis.from_url(os.environ["TOMATO_REDIS_URL"]) as redis, asyncio.timeout(10):
        while True:
            entries: Any = await redis.xrange("tomato:traces")
            events = [json.loads(next(iter(fields.values()))) for _, fields in entries]
            if mine := [e for e in events if e.get("request_id") == request_id]:
                break
            await asyncio.sleep(0.05)
    event = TraceEvent.model_validate(mine[0])
    row = event.model_dump(exclude={"attempts"}) | {
        "attempts": event.model_dump(mode="json")["attempts"]
    }
    engine = create_async_engine(platform.database)
    async with engine.begin() as db:
        await db.execute(insert(RequestTrace).values(row))
    await engine.dispose()
    return event


@pytest.mark.integration
async def test_sessions_keep_their_variant_and_see_its_version(platform: Platform) -> None:
    lab = await new_lab(platform)
    before = await lab.in_session("session-0000")
    assert variant(before) is None and before.headers["x-tomato-prompt"] == "greeter@1"
    started = await lab.start()
    assert "salt" not in started and started["status"] == "running"

    async def applies() -> bool:
        return variant(await lab.in_session("session-0000")) is not None

    await eventually(applies)  # announced to the gateway, which caches settings for a minute
    seen: dict[str, str] = {}
    for n in range(30):
        session = f"session-{n:04d}"
        for _ in range(2):
            reply = await lab.in_session(session)
            name = variant(reply)
            assert name in ("brevity=control", "brevity=brief")
            assert seen.setdefault(session, name) == name, "a session keeps its variant"
            version = "1" if name == "brevity=control" else "2"
            assert reply.headers["x-tomato-prompt"] == f"greeter@{version}"
    assert set(seen.values()) == {"brevity=control", "brevity=brief"}
    team_wide = {variant(await lab.in_session(None)) for _ in range(5)}
    assert len(team_wide) == 1, "without a session, the whole team is one unit"
    pinned = await lab.ask(tomato={"prompt": "greeter", "version": 2, "session": "session-0001"})
    assert variant(pinned) is None, "an explicit version is never overridden"
    assert pinned.headers["x-tomato-prompt"] == "greeter@2"
    plain = await lab.ask(tomato=None)
    assert variant(plain) is None and "x-tomato-prompt" not in plain.headers

    event = await stored_trace(
        platform, (await lab.in_session("session-0003")).headers["x-request-id"]
    )
    assert event.experiment_id == uuid.UUID(started["id"])
    assert event.variant == seen["session-0003"].split("=")[1]
    assert event.experiment_unit and len(event.experiment_unit) == 16
    assert event.finish_reason == "stop" and event.model_refusal is False
    assert "session-0003" not in event.model_dump_json(), "the session itself is never kept"


@pytest.mark.integration
async def test_rolling_back_sends_every_request_to_the_active_version(platform: Platform) -> None:
    lab = await new_lab(platform)
    started = await lab.start(
        variants=[
            {"name": "control", "version": 1, "weight": 1},
            {"name": "brief", "version": 2, "weight": 99},
        ]
    )
    url = f"{lab.experiments}/{started['id']}"

    async def treated() -> bool:
        return variant(await lab.in_session(new_session())) == "brevity=brief"

    await eventually(treated)
    await lab.start(409, name="another")  # one running experiment per prompt
    ended = await platform.admin.post(f"{url}/rollback", json={"note": "longer answers"})
    assert ended.status_code == 200, ended.text
    assert (ended.json()["status"], ended.json()["active_version"]) == ("rolled_back", 1)

    async def back() -> bool:
        reply = await lab.in_session("session-0001")
        return variant(reply) is None and reply.headers["x-tomato-prompt"] == "greeter@1"

    await eventually(back)
    for n in range(20):
        reply = await lab.in_session(f"session-{n:04d}")
        assert (variant(reply), reply.headers["x-tomato-prompt"]) == (None, "greeter@1")
    assert (await platform.admin.post(f"{url}/rollback", json={})).status_code == 409
    assert (await platform.admin.get(f"{url}/report")).status_code == 200, "still readable"
    await lab.start(409)  # a name is not reused, so old reports stay unambiguous
    again = await lab.start(name="brevity-2")
    listed = (await platform.admin.get(lab.experiments)).json()
    assert [e["name"] for e in listed] == ["brevity-2", "brevity"]
    assert again["status"] == "running"
    audit = (await platform.admin.get("/api/admin/audit?limit=50")).json()
    actions = [e["action"] for e in audit if e["action"].startswith("experiment.")]
    assert actions == ["experiment.started", "experiment.rolled_back", "experiment.started"]


@pytest.mark.integration
async def test_what_cannot_start(platform: Platform) -> None:
    made = await new_registry(platform)
    lab = Lab(platform, made.team, made.key)
    await lab.save(template("v1"))
    await lab.save(template("v2"))
    await lab.start(409)  # nothing is active, so a rollback would have nowhere to go
    await lab.promote(1, None)
    unknown = [
        {"name": "control", "version": 1, "weight": 50},
        {"name": "b", "version": 7, "weight": 50},
    ]
    await lab.start(404, variants=unknown)
    await lab.start(422, variants=[{"name": "control", "version": 1, "weight": 100}])
    await lab.start(422, note="Ask asha@example.com")
    missing = await platform.admin.post(f"{made.team}/prompts/nothing/experiments", json={})
    assert missing.status_code in (404, 422)
    together = await asyncio.gather(
        *(
            platform.admin.post(
                lab.experiments,
                json={"name": f"race-{n}", "variants": SPLIT.model_dump()["variants"]},
            )
            for n in range(4)
        )
    )
    assert sorted(r.status_code for r in together) == [201, 409, 409, 409]


@pytest.mark.integration
async def test_requests_with_a_bad_session_are_refused(platform: Platform) -> None:
    lab = await new_lab(platform)
    for options in (
        {"prompt": "greeter", "session": "asha@example.com"},
        {"session": "session-0001"},
    ):
        reply = await lab.ask(tomato=options)
        assert reply.status_code == 400, reply.text


@pytest.mark.integration
async def test_the_cache_is_split_by_variant(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    lab = await new_lab(await start_platform(TOMATO_CACHE_TIMEOUT_SECONDS="5"))

    async def warm() -> bool:
        return "warming_up" not in (await lab.ask(tomato=None)).headers["x-tomato-cache"]

    await eventually(warm, limit=30)
    pinned = {"prompt": "greeter", "version": 1}

    async def cached_outside() -> bool:
        reply = await lab.ask(tomato=pinned)
        return reply.headers["x-tomato-cache"].startswith("hit")

    await eventually(
        cached_outside, limit=30
    )  # version 1's answer is stored, outside any experiment
    await lab.start(
        variants=[
            {"name": "control", "version": 1, "weight": 99},
            {"name": "brief", "version": 2, "weight": 1},
        ]
    )
    firsts: list[str] = []

    async def in_experiment() -> bool:
        reply = await lab.in_session(new_session())
        if variant(reply) == "brevity=control":
            firsts.append(reply.headers["x-tomato-cache"].split(";")[0])
        return bool(firsts)

    await eventually(in_experiment, limit=30)
    assert firsts[0] == "miss", "the same version's answer from outside the experiment is not used"

    async def hit_inside() -> bool:
        reply = await lab.in_session(new_session())
        return variant(reply) == "brevity=control" and reply.headers["x-tomato-cache"].startswith(
            "hit"
        )

    await eventually(hit_inside, limit=30)  # inside its own variant, the cache works as usual
    outside = await lab.ask(tomato=pinned)
    assert outside.headers["x-tomato-cache"].startswith("hit"), "and the outside entry is intact"


@pytest.mark.integration
async def test_feedback_is_only_for_the_teams_own_experiment_requests(platform: Platform) -> None:
    lab = await new_lab(platform)
    await lab.start()

    async def assigned() -> bool:
        return variant(await lab.in_session("session-0001")) is not None

    await eventually(assigned)
    reply = await lab.in_session("session-0001")
    request_id = reply.headers["x-request-id"]

    async def report(body: dict[str, Any], key: str = lab.key) -> httpx.Response:
        return await platform.gateway.post("/v1/tomato/feedback", json=body, headers=bearer(key))

    early = await report({"request_id": request_id, "outcome": "success"})
    assert (early.status_code, early.json()["error"]["code"]) == (404, "request_not_found")
    await stored_trace(platform, request_id)
    said = await report({"request_id": request_id, "outcome": "success", "score": 0.8})
    assert said.status_code == 200, said.text
    assert (said.json()["variant"], said.json()["score"]) == (
        str(variant(reply)).split("=")[1],
        0.8,
    )
    assert said.headers["cache-control"] == "no-store"
    changed = await report({"request_id": request_id, "outcome": "failure"})
    assert changed.json()["outcome"] == "failure"
    rows = await platform.sql(
        "SELECT count(*)::text || ':' || max(outcome) FROM request_feedback WHERE request_id = $1",
        request_id,
    )
    assert rows == "1:failure", "a later report replaces the earlier one"

    _, other = await platform.team(rpm=100)
    stolen = await report({"request_id": request_id, "outcome": "success"}, other["api_key"])
    assert stolen.status_code == 404, "another team cannot report on it"
    outside = (await lab.ask(tomato=None)).headers["x-request-id"]
    await stored_trace(platform, outside)
    assert (await report({"request_id": outside, "outcome": "success"})).status_code == 404
    for bad in (
        {"request_id": request_id, "outcome": "great"},
        {"request_id": request_id, "outcome": "success", "score": 2},
        {"request_id": "req_x", "outcome": "success"},
        {"request_id": request_id, "outcome": "success", "comment": "loved it"},
    ):
        assert (await report(bad)).status_code == 400, bad
    assert (
        await report({"request_id": request_id, "outcome": "success"}, "tmt_wrong")
    ).status_code == 401


@pytest.mark.integration
async def test_the_report_on_a_known_dataset(platform: Platform) -> None:
    lab = await new_lab(platform)
    started = await lab.start()
    experiment = uuid.UUID(started["id"])
    team_id = uuid.UUID(lab.team.rsplit("/", 1)[1])
    now = datetime.now(UTC)
    traces: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []
    feedback: list[tuple[str, str, float | None]] = []

    def request(n: int, arm: str, outcome: str, ms: int, unit: str, **extra: Any) -> str:
        request_id = f"req_{n:032x}"
        traces.append(
            {
                "request_id": request_id,
                "started_at": now - timedelta(minutes=1),
                "provider_mode": "fixture",
                "team_id": team_id,
                "status": 200 if outcome == "ok" else 502,
                "outcome": outcome,
                "total_ms": ms,
                "fallback": False,
                "repair": "none",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_inr": Decimal(0),
                "billing": "none",
                "redactions": {},
                "decision": {},
                "attempts": [],
                "experiment_id": experiment,
                "variant": arm,
                "experiment_unit": unit,
                "finish_reason": "stop" if outcome == "ok" else None,
            }
            | extra
        )
        return request_id

    # Control: 10 requests from 5 units, 1 failed, each charged INR 1, 6 of 8 reports good.
    for n in range(10):
        rid = request(n, "control", "failed" if n == 0 else "ok", 100 + 10 * n, f"{n % 5:016x}")
        ledger.append(entry(team_id, "1", request_id=rid))
        if n >= 2:
            feedback.append((rid, "success" if n < 8 else "failure", None))
    # Brief: 10 requests from 10 units, none failed, INR 0.5 each, one cut off, 8 of 8 good.
    for n in range(10, 20):
        cut = {"finish_reason": "length"} if n == 10 else {}
        rid = request(n, "brief", "ok", 50 + n, f"{n:016x}", **cut)
        ledger.append(entry(team_id, "0.5", request_id=rid))
        ledger.append(entry(team_id, "0", "reserved", request_id=rid, hold_inr=Decimal(3)))
        if n >= 12:
            feedback.append((rid, "success", 0.5 if n == 12 else None))
    # Another team's ledger entry with a matching request ID is not this experiment's cost.
    ledger.append(entry(uuid.uuid4(), "99", request_id="req_" + "0" * 32))
    engine = create_async_engine(platform.database)
    async with engine.begin() as db:
        await db.execute(insert(RequestTrace), traces)
        await db.execute(insert(UsageEntry), ledger)
        rows = [
            {"request_id": rid, "team_id": team_id, "experiment_id": experiment, "variant": arm,
             "outcome": outcome, "score": score}
            for (rid, outcome, score), arm in zip(
                feedback, ["control"] * 8 + ["brief"] * 8, strict=True
            )
        ]  # fmt: skip
        await db.execute(insert(RequestFeedback), rows)
    await engine.dispose()

    seen = (await platform.admin.get(f"{lab.experiments}/{experiment}/report")).json()
    control, brief = seen["variants"]
    assert (control["name"], control["requests"], control["units"]) == ("control", 10, 5)
    assert (control["ok"], control["failed"]) == (9, 1)
    assert round(control["error_rate"]["rate"], 3) == 0.1
    assert control["total_ms"]["count"] == 9 and control["total_ms"]["p50"] == 150
    assert Decimal(control["spend_inr"]) == 10 and Decimal(control["cost_per_request_inr"]) == 1
    assert control["feedback"]["reports"] == 8 and control["feedback"]["successes"] == 6
    assert Decimal(control["cost_per_success_inr"]) == Decimal(10) / 6
    assert control["compared_with_control"] is None

    assert (brief["requests"], brief["units"], brief["failed"], brief["cut_off"]) == (10, 10, 0, 1)
    assert brief["finish_reasons"] == {"stop": 9, "length": 1}
    assert Decimal(brief["spend_inr"]) == 5, (
        "the reserved hold and the other team's charge are left out"
    )
    assert brief["feedback"]["success_rate"]["rate"] == 1 and brief["feedback"]["mean_score"] == 0.5
    better = brief["compared_with_control"]["success_rate"]
    assert better["rate"] == pytest.approx(0.25) and better["low"] < 0 < better["high"]
    assert any("Fewer than 30 feedback reports for control, brief" in n for n in seen["notes"])
    assert seen["provider_mode"] == "fixture"
