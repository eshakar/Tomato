"""Teams, keys, hooks and the gateway's view of them, with both applications on one database."""

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.app import create_app as create_control
from apps.gateway.app import create_app as create_gateway
from apps.gateway.directory import TeamDirectory
from shared.config import ControlSettings, GatewaySettings
from shared.models import CacheCount, CacheEntry

pytestmark = pytest.mark.integration
ADMIN_TOKEN = "test-admin-token-" + "a" * 32
PROBE = "/v1/tomato/probe"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Platform:
    public: httpx.AsyncClient  # control API without credentials
    admin: httpx.AsyncClient
    gateway: httpx.AsyncClient
    directory: TeamDirectory
    database: str

    async def team(self, **config: Any) -> tuple[str, dict[str, Any]]:
        """Creates a team with one key. Returns its admin URL and the issued key."""
        created = await self.admin.post("/api/admin/teams", json={"name": "t", "config": config})
        assert created.status_code == 201, created.text
        url = f"/api/admin/teams/{created.json()['id']}"
        issued = await self.admin.post(f"{url}/keys")
        assert issued.status_code == 201, issued.text
        return url, issued.json()

    async def probe(self, secret: str) -> httpx.Response:
        return await self.gateway.get(PROBE, headers=bearer(secret))

    async def sql(self, statement: str, *args: object) -> Any:
        conn = await asyncpg.connect(self.database.replace("+asyncpg", "", 1))
        try:
            return await conn.fetchval(statement, *args)
        finally:
            await conn.close()


async def eventually(condition: Callable[[], Awaitable[bool]], limit: float = 5) -> None:
    deadline = time.monotonic() + limit
    while not await condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        await asyncio.sleep(0.02)


@pytest.fixture
async def start(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[Callable[..., Awaitable[Platform]]]:
    async with contextlib.AsyncExitStack() as stack:

        async def client(app: FastAPI, **headers: str) -> httpx.AsyncClient:
            transport = httpx.ASGITransport(app, raise_app_exceptions=False)
            return await stack.enter_async_context(
                httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers)
            )

        async def run(**overrides: str) -> Platform:
            env = {
                "TOMATO_DATABASE_URL": migrated_database,
                "TOMATO_REDIS_URL": redis_url,
                "TOMATO_PORT": "8000",
                "TOMATO_ADMIN_TOKEN": ADMIN_TOKEN,
                "TOMATO_EVAL_ENABLED": "true",
                # Long, so a passing test proves invalidation rather than expiry.
                "TOMATO_CONFIG_CACHE_TTL_SECONDS": "60",
            }
            for name, value in (env | overrides).items():
                monkeypatch.setenv(name, value)
            control, gateway = create_control(ControlSettings()), create_gateway(GatewaySettings())
            for app in (control, gateway):
                await stack.enter_async_context(app.router.lifespan_context(app))
            directory: TeamDirectory = gateway.state.directory

            async def listening() -> bool:
                return directory.listening

            await eventually(listening)
            return Platform(
                public=await client(control),
                admin=await client(control, **bearer(ADMIN_TOKEN)),
                gateway=await client(gateway),
                directory=directory,
                database=migrated_database,
            )

        yield run


@pytest.fixture
async def platform(start: Callable[..., Awaitable[Platform]]) -> Platform:
    return await start()


# Evaluator hooks


@pytest.mark.parametrize(
    ("request_args", "expected"),
    [
        ({}, {}),
        ({"json": {}}, {}),
        ({"json": {"rpm": 10}}, {"rpm": 10}),
        ({"json": {"budget_inr": 0}}, {"monthly_budget_inr": 0}),
        ({"json": {"rpm": 0}}, {"rpm": 0}),
        ({"json": {"budget_inr": 0.00001}}, {"monthly_budget_inr": 0.00001}),
        ({"json": {"rpm": None, "unknown": 1}}, {}),
        # curl -d sends a form content type; the contract only says "a body"
        (
            {
                "content": '{"blocked_topics":[" Gambling ","gambling",""]}',
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
            {"blocked_topics": ["gambling"]},
        ),
        (
            {"json": {"rpm": 10, "budget_inr": 25, "blocked_topics": ["gambling"]}},
            {"rpm": 10, "monthly_budget_inr": 25, "blocked_topics": ["gambling"]},
        ),
    ],
)
async def test_eval_team_accepts_any_subset(
    platform: Platform, request_args: dict[str, Any], expected: dict[str, Any]
) -> None:
    reply = await platform.public.post("/api/eval/team", **request_args)
    assert reply.status_code == 200, reply.text
    assert list(reply.json()) == ["api_key"]
    assert reply.headers["cache-control"] == "no-store"
    probe = await platform.probe(reply.json()["api_key"])
    assert probe.status_code == 200
    config = probe.json()["config"]
    config["monthly_budget_inr"] = float(config["monthly_budget_inr"])
    defaults = {
        "rpm": 60,
        "monthly_budget_inr": 500,
        "blocked_topics": [],
        "route_strategy": "cheapest",
        "allowed_models": [],
    }
    assert config | defaults | expected == config
    assert await platform.sql("SELECT count(*) FROM teams") == 1
    assert await platform.sql("SELECT count(*) FROM api_keys") == 1


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ('{"rpm":-1}', 422),
        ('{"budget_inr":-0.01}', 422),
        ('{"budget_inr":NaN}', 422),
        ('{"blocked_topics":"gambling"}', 422),
        ("[]", 422),
        ("{", 400),
        ("x" * 70_000, 413),
    ],
)
async def test_eval_team_refuses_bad_input_and_creates_nothing(
    platform: Platform, body: str, status: int
) -> None:
    assert (await platform.public.post("/api/eval/team", content=body)).status_code == status
    assert await platform.sql("SELECT count(*) FROM teams") == 0


async def test_providers_hook_matches_the_contract(platform: Platform) -> None:
    reply = await platform.public.get("/api/eval/providers")
    assert (reply.status_code, reply.json()) == (200, {"providers": ["openai", "gemini"]})


async def test_disabled_hooks_do_not_exist(start: Callable[..., Awaitable[Platform]]) -> None:
    platform = await start(TOMATO_EVAL_ENABLED="false")
    assert (await platform.public.post("/api/eval/team")).status_code == 404
    assert (await platform.public.get("/api/eval/providers")).status_code == 404
    assert await platform.sql("SELECT count(*) FROM teams") == 0


async def test_evaluator_teams_expire_and_are_limited(
    start: Callable[..., Awaitable[Platform]],
) -> None:
    platform = await start(TOMATO_EVAL_MAX_TEAMS_PER_HOUR="2")
    first = (await platform.public.post("/api/eval/team")).json()["api_key"]
    assert (await platform.probe(first)).json()["key_valid_until"] is not None
    assert (await platform.public.post("/api/eval/team")).status_code == 200
    limited = await platform.public.post("/api/eval/team")
    assert (limited.status_code, limited.headers["retry-after"]) == (429, "60")

    await platform.sql("UPDATE teams SET expires_at = now() - interval '1 second'")

    async def expired() -> bool:
        return (await platform.probe(first)).status_code == 401

    await eventually(expired)
    # Kept apart from real teams in the default admin list.
    assert (await platform.admin.get("/api/admin/teams")).json() == []
    assert len((await platform.admin.get("/api/admin/teams?kind=evaluator")).json()) == 2


# Admin access


@pytest.mark.parametrize("token", [None, "", "wrong", ADMIN_TOKEN + "x", ADMIN_TOKEN[:-1]])
async def test_every_admin_route_needs_the_token(platform: Platform, token: str | None) -> None:
    headers = {} if token is None else bearer(token)
    team = f"/api/admin/teams/{uuid.uuid4()}"
    key = f"{team}/keys/{uuid.uuid4()}"
    for method, path in (
        ("GET", "/api/admin/teams"),
        ("POST", "/api/admin/teams"),
        ("GET", team),
        ("PATCH", team),
        ("GET", f"{team}/keys"),
        ("POST", f"{team}/keys"),
        ("POST", f"{key}/rotate"),
        ("DELETE", key),
        ("GET", f"{team}/usage"),
        ("GET", f"{team}/ledger"),
        ("GET", f"{team}/cache"),
        ("DELETE", f"{team}/cache"),
        ("GET", "/api/admin/audit"),
        ("GET", "/api/admin/traces"),
        ("GET", "/api/admin/traces/health"),
        ("GET", "/api/admin/traces/req_x"),
        ("GET", "/api/admin/metrics/summary"),
        ("GET", "/api/admin/metrics/series"),
        ("GET", "/api/admin/metrics/providers"),
        ("GET", "/api/admin/metrics/spend"),
    ):
        reply = await platform.public.request(method, path, headers=headers)
        assert reply.status_code == 401, f"{method} {path}"


async def test_team_keys_and_admin_tokens_are_not_interchangeable(platform: Platform) -> None:
    _, issued = await platform.team()
    as_team = await platform.public.get("/api/admin/teams", headers=bearer(issued["api_key"]))
    assert as_team.status_code == 401
    assert (await platform.probe(ADMIN_TOKEN)).status_code == 401


# Keys


async def test_key_is_shown_once_and_stored_only_as_a_hash(platform: Platform) -> None:
    url, issued = await platform.team()
    secret = issued["api_key"]
    assert secret.startswith(issued["prefix"]) and len(secret) >= 47
    for path in (f"{url}/keys", url, "/api/admin/teams", "/api/admin/audit"):
        assert secret not in (await platform.admin.get(path)).text
    stored = await platform.sql("SELECT string_agg(k::text, '') FROM api_keys k")
    assert secret not in stored


@pytest.mark.parametrize(
    "header", [None, "Basic abc", "Bearer", "Bearer x", "Bearer tmt_" + "x" * 43]
)
async def test_bad_credentials_all_get_the_same_openai_shaped_error(
    platform: Platform, header: str | None
) -> None:
    headers = {} if header is None else {"Authorization": header}
    reply = await platform.gateway.get(PROBE, headers=headers)
    assert reply.status_code == 401
    assert reply.headers["www-authenticate"] == "Bearer"
    error = reply.json()["error"]
    assert (error["code"], error["type"]) == ("invalid_api_key", "invalid_request_error")
    assert set(error) == {"message", "type", "param", "code"}


async def test_unknown_gateway_paths_use_the_openai_error_shape(platform: Platform) -> None:
    reply = await platform.gateway.get("/v1/nothing")
    assert (reply.status_code, reply.json()["error"]["code"]) == (404, "not_found")


async def test_revocation_reaches_a_gateway_that_has_cached_the_key(platform: Platform) -> None:
    url, issued = await platform.team()
    assert (await platform.probe(issued["api_key"])).status_code == 200
    revoked = await platform.admin.delete(f"{url}/keys/{issued['id']}")
    assert revoked.json()["revoked_at"] is not None

    async def refused() -> bool:
        return (await platform.probe(issued["api_key"])).status_code == 401

    await eventually(refused)
    again = await platform.admin.delete(f"{url}/keys/{issued['id']}")
    assert again.json() == revoked.json(), "revoking twice must change nothing"


async def test_rotation_replaces_at_once_or_after_an_overlap(platform: Platform) -> None:
    url, first = await platform.team()
    second = (await platform.admin.post(f"{url}/keys/{first['id']}/rotate")).json()
    assert (await platform.probe(first["api_key"])).status_code == 401
    assert (await platform.probe(second["api_key"])).status_code == 200
    assert (await platform.admin.post(f"{url}/keys/{first['id']}/rotate")).status_code == 409

    third = (
        await platform.admin.post(f"{url}/keys/{second['id']}/rotate", json={"overlap_seconds": 1})
    ).json()
    assert (await platform.probe(second["api_key"])).status_code == 200
    assert (await platform.probe(third["api_key"])).status_code == 200

    async def overlap_ended() -> bool:
        return (await platform.probe(second["api_key"])).status_code == 401

    await eventually(overlap_ended)  # from the cached end time: nothing changes in the database


# Settings


async def test_changes_reach_the_gateway_and_leave_other_teams_alone(platform: Platform) -> None:
    url_a, key_a = await platform.team(rpm=10)
    _, key_b = await platform.team(rpm=20)
    before_b = (await platform.probe(key_b["api_key"])).json()
    assert (await platform.probe(key_a["api_key"])).json()["config"]["rpm"] == 10

    patch = {"config": {"rpm": 11, "monthly_token_cap": None}, "expected_version": 1}
    updated = await platform.admin.patch(url_a, json=patch)
    assert updated.json()["config_version"] == 2

    async def applied() -> bool:
        seen = (await platform.probe(key_a["api_key"])).json()
        return bool(seen["config_version"] == 2 and seen["config"]["rpm"] == 11)

    await eventually(applied)
    assert (await platform.probe(key_a["api_key"])).json()["config"]["monthly_token_cap"] is None
    assert (await platform.probe(key_b["api_key"])).json() == before_b

    stale = await platform.admin.patch(url_a, json=patch)
    assert stale.status_code == 409
    same = await platform.admin.patch(url_a, json={"config": {"rpm": 11}})
    assert same.json()["config_version"] == 2, "a change to nothing must not raise the version"


@pytest.mark.parametrize(
    "config",
    [
        {"rpm": -1},
        {"rpm": None},
        {"monthly_budget_inr": -1},
        {"route_strategy": "random"},
        {"cache_similarity_threshold": 1.1},
        {"cache_ttl_seconds": 0},
        {"typo": 1},
    ],
)
async def test_invalid_settings_are_refused(platform: Platform, config: dict[str, Any]) -> None:
    url, _ = await platform.team()
    assert (await platform.admin.patch(url, json={"config": config})).status_code == 422
    assert (await platform.admin.get(url)).json()["config_version"] == 1


async def test_deactivating_a_team_stops_its_keys_until_reactivated(platform: Platform) -> None:
    url, issued = await platform.team()
    for active, expected in ((False, 401), (True, 200)):
        await platform.admin.patch(url, json={"active": active})

        async def seen(expected: int = expected) -> bool:
            return (await platform.probe(issued["api_key"])).status_code == expected

        await eventually(seen)


async def test_a_key_id_only_works_under_its_own_team(platform: Platform) -> None:
    url_a, key_a = await platform.team()
    url_b, _ = await platform.team()
    assert (await platform.admin.delete(f"{url_b}/keys/{key_a['id']}")).status_code == 404
    assert (await platform.admin.post(f"{url_b}/keys/{key_a['id']}/rotate")).status_code == 404
    assert key_a["prefix"] not in (await platform.admin.get(f"{url_b}/keys")).text
    assert (await platform.probe(key_a["api_key"])).status_code == 200
    team_id = url_a.rsplit("/", 1)[1]
    assert (await platform.probe(key_a["api_key"])).json()["team_id"] == team_id


async def test_audit_trail_records_who_changed_what(platform: Platform) -> None:
    url, issued = await platform.team(rpm=10)
    await platform.admin.patch(url, json={"config": {"rpm": 12, "monthly_budget_inr": 500}})
    await platform.admin.delete(f"{url}/keys/{issued['id']}")
    await platform.team()
    team_id = url.rsplit("/", 1)[1]
    entries = (await platform.admin.get(f"/api/admin/audit?team_id={team_id}")).json()
    assert [e["action"] for e in entries] == [
        "key.revoked",
        "team.updated",
        "key.issued",
        "team.created",
    ]
    assert {e["actor"] for e in entries} == {"admin"}
    assert entries[1]["detail"]["changes"] == {"rpm": [10, 12]}


# The gateway's cache


async def test_losing_the_notification_connection_never_serves_stale_settings(
    platform: Platform,
) -> None:
    url, issued = await platform.team(rpm=10)
    await platform.probe(issued["api_key"])
    await platform.sql(
        "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
        "WHERE datname = current_database() AND query LIKE 'LISTEN%' AND pid <> pg_backend_pid()"
    )

    async def dropped() -> bool:
        return not platform.directory.listening

    await eventually(dropped)
    await platform.admin.patch(url, json={"config": {"rpm": 99}})
    assert (await platform.probe(issued["api_key"])).json()["config"]["rpm"] == 99

    async def reconnected() -> bool:
        return platform.directory.listening

    await eventually(reconnected)


async def test_a_change_during_a_read_is_not_cached(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, issued = await platform.team(rpm=10)
    load = platform.directory._load

    async def slow_load(digest: bytes) -> Any:
        old = await load(digest)
        await platform.admin.patch(url, json={"config": {"rpm": 11}})
        await asyncio.sleep(0.3)  # the notification arrives while this read is still open
        return old

    monkeypatch.setattr(platform.directory, "_load", slow_load)
    await platform.probe(issued["api_key"])
    monkeypatch.setattr(platform.directory, "_load", load)
    assert (await platform.probe(issued["api_key"])).json()["config"]["rpm"] == 11


async def test_cache_is_used_and_bounded(platform: Platform) -> None:
    keys = [(await platform.team())[1]["api_key"] for _ in range(3)]
    platform.directory._max_entries = 2
    for key in keys:
        await platform.probe(key)
    assert len(platform.directory._cache) == 2


async def test_database_outage_is_a_503_not_a_401(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(_: bytes) -> None:
        raise OSError("canary-secret host refused")

    monkeypatch.setattr(platform.directory, "_load", unreachable)
    reply = await platform.probe("tmt_" + "y" * 43)
    assert (reply.status_code, reply.json()["error"]["type"]) == (503, "server_error")
    assert "canary" not in reply.text


async def test_allowed_models_are_checked_against_the_catalogue(platform: Platform) -> None:
    url, issued = await platform.team(allowed_models=["openai/gpt-6-luna", "gpt-6-luna"])
    seen = (await platform.probe(issued["api_key"])).json()["config"]["allowed_models"]
    assert seen == ["gpt-6-luna"], "names are stored in one form, once"
    refused = await platform.admin.patch(url, json={"config": {"allowed_models": ["gpt-typo"]}})
    assert refused.status_code == 422
    assert "gemini-3.8-flash" in refused.text, "the reply lists the real names"


async def test_chat_needs_a_valid_key_and_uses_the_teams_models(platform: Platform) -> None:
    _, issued = await platform.team(allowed_models=["gemini-3.8-flash"])
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    path = "/v1/chat/completions"
    assert (await platform.gateway.post(path, json=body)).status_code == 401
    reply = await platform.gateway.post(path, json=body, headers=bearer(issued["api_key"]))
    assert (reply.status_code, reply.json()["model"]) == (200, "gemini-3.8-flash")


async def test_admins_can_see_spending_and_the_ledger(platform: Platform) -> None:
    url, issued = await platform.team(monthly_budget_inr=5, monthly_token_cap=None)
    other, _ = await platform.team()
    body = {"messages": [{"role": "user", "content": "hi"}]}
    headers = bearer(issued["api_key"])
    reply = await platform.gateway.post("/v1/chat/completions", json=body, headers=headers)
    assert reply.status_code == 200
    usage = (await platform.admin.get(f"{url}/usage")).json()
    assert usage["spent_tokens"] == reply.json()["usage"]["total_tokens"]
    assert float(usage["spent_inr"]) > 0 == float(usage["reserved_inr"])
    assert float(usage["remaining_inr"]) == pytest.approx(5 - float(usage["spent_inr"]))
    assert (usage["token_cap"], usage["period"][-2:]) == (None, "01")
    rows = (await platform.admin.get(f"{url}/ledger")).json()
    assert [row["entry"] for row in rows] == ["settled", "reserved"], "newest first"
    assert rows[0]["request_id"] == reply.headers["x-request-id"]
    older = (await platform.admin.get(f"{url}/ledger?before_id={rows[0]['id']}")).json()
    assert older == rows[1:]
    assert (await platform.admin.get(f"{other}/ledger")).json() == []


async def test_admins_can_see_and_clear_a_teams_cache(
    platform: Platform, migrated_database: str
) -> None:
    url, _ = await platform.team(cache_ttl_seconds=60)
    empty = (await platform.admin.get(f"{url}/cache")).json()
    assert (empty["entries"], empty["hits"], empty["hit_rate"]) == (0, 0, None)
    now, team_id = datetime.now(UTC), uuid.UUID(url.rsplit("/", 1)[1])

    def entry(name: str, age: int) -> dict[str, Any]:
        moment = now - timedelta(seconds=age)
        text = {"model": "m", "question": name, "answer": "a", "embedding": [1.0] * 384}
        times = {"created_at": moment, "expires_at": moment + timedelta(hours=1)}
        return {"team_id": team_id, "scope": b"s", "question_hash": name.encode(), **text, **times}

    counts = [("hit", "", 0, 3), ("miss", "numbers", 0, 1), ("bypass", "chaos", 1, 5)]
    counts.append(("hit", "", 30, 100))
    engine = create_async_engine(migrated_database)
    async with engine.begin() as db:
        await db.execute(insert(CacheEntry), [entry("new", 5), entry("too old", 90)])
        for result, reason, days, count in counts:
            day = now.date() - timedelta(days=days)
            values = {"day": day, "result": result, "reason": reason, "count": count}
            await db.execute(insert(CacheCount).values(team_id=team_id, **values))
    await engine.dispose()

    view = (await platform.admin.get(f"{url}/cache")).json()
    assert (view["entries"], view["hits"], view["misses"], view["hit_rate"]) == (1, 3, 1, 0.75)
    assert (view["miss_reasons"], view["bypass_reasons"]) == ({"numbers": 1}, {"chaos": 5})
    assert (await platform.admin.get(f"{url}/cache?days=31")).json()["hits"] == 103
    other, _ = await platform.team()
    assert (await platform.admin.delete(f"{other}/cache")).json() == {"removed": 0}
    assert (await platform.admin.delete(f"{url}/cache")).json() == {"removed": 2}
    audit = (await platform.admin.get(f"/api/admin/audit?team_id={team_id}")).json()
    assert (audit[0]["action"], audit[0]["detail"]) == ("cache.cleared", {"removed": 2})
