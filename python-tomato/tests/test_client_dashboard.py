"""The client dashboard: a team signs in with one of its keys and sees only its own figures."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.app import create_app
from shared.config import ControlSettings
from shared.keys import generate_key
from shared.models import ApiKey, RequestTrace, Team, UsageEntry
from shared.teams import TeamConfig
from tests.test_reports import DAY, NOON, TRACES, A, B, entry

pytestmark = pytest.mark.integration
SESSION = "/api/client/session"
DASHBOARD = {"X-Tomato-Client": "1"}
KEY_A, KEY_B, OLD_B, SHADOW = (generate_key() for _ in range(4))
OLD_B_ID, SHADOW_TEAM = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
async def setup(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    for name, value in {
        "TOMATO_DATABASE_URL": migrated_database,
        "TOMATO_REDIS_URL": redis_url,
        "TOMATO_PORT": "8000",
        "TOMATO_ADMIN_TOKEN": "a" * 32,
        "TOMATO_TRACE_STREAM": f"test:{uuid.uuid4().hex}",
    }.items():
        monkeypatch.setenv(name, value)
    engine = create_async_engine(migrated_database)
    config = TeamConfig().model_dump()
    async with engine.begin() as db:
        teams = [
            {"id": A, "name": "Alpha", "kind": "standard"} | config,
            {"id": B, "name": "Beta", "kind": "standard"} | config,
            {"id": SHADOW_TEAM, "name": "Beta shadow", "kind": "shadow"} | config,
        ]
        await db.execute(insert(Team), teams)
        # One bulk insert takes its columns from the first row, so every row names them all.
        keys = [
            {"id": uuid.uuid4(), "team_id": team, "prefix": key.prefix, "key_hash": key.key_hash,
             "created_at": NOON - timedelta(days=age)}
            for team, key, age in ((A, KEY_A, 0), (B, KEY_B, 0), (SHADOW_TEAM, SHADOW, 0))
        ] + [
            {"id": OLD_B_ID, "team_id": B, "prefix": OLD_B.prefix, "key_hash": OLD_B.key_hash,
             "created_at": NOON - timedelta(days=30)}
        ]  # fmt: skip
        await db.execute(insert(ApiKey), keys)
        await db.execute(insert(RequestTrace), TRACES)
        await db.execute(
            insert(UsageEntry),
            [
                entry(A, "1.5"),
                entry(A, "2.5", "estimated", request_id="req_other"),
                entry(B, "7"),
                entry(B, "0.25", model="gemini-3.8-flash", provider="gemini"),
                entry(B, "100", provider_mode="real"),
                entry(B, "100", at=NOON - timedelta(days=1)),
            ],
        )
    await engine.dispose()
    app = create_app(ControlSettings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as browser,
    ):
        yield browser, migrated_database.replace("+asyncpg", "", 1)


async def sign_in(browser: httpx.AsyncClient, secret: str) -> httpx.Response:
    return await browser.post(SESSION, json={"api_key": secret}, headers=DASHBOARD)


async def get(browser: httpx.AsyncClient, path: str, **params: Any) -> Any:
    reply = await browser.get(f"/api/client/{path}", params=DAY | params)
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    return reply.json()


async def sql(database: str, statement: str, *args: object) -> Any:
    conn = await asyncpg.connect(database)
    try:
        return await conn.fetchval(statement, *args)
    finally:
        await conn.close()


async def test_signing_in_keeps_only_a_session(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, database = setup
    assert (await browser.get(SESSION)).json() is None
    signed = await sign_in(browser, KEY_B.secret)
    assert signed.status_code == 200, signed.text
    assert (signed.json()["team_name"], signed.json()["key_prefix"]) == ("Beta", KEY_B.prefix)
    cookie = signed.headers["set-cookie"]
    for part in ("tomato_client=", "HttpOnly", "SameSite=strict", "Path=/api/client"):
        assert part in cookie
    assert KEY_B.secret not in cookie + signed.text
    assert (await browser.get(SESSION)).json()["team_name"] == "Beta"

    token = browser.cookies["tomato_client"]
    stored = await sql(database, "SELECT encode(token_hash, 'escape') FROM client_sessions")
    assert token not in stored
    assert (await browser.delete(SESSION)).status_code == 403, "needs the dashboard header"
    assert (await browser.delete(SESSION, headers=DASHBOARD)).status_code == 204
    late = {"Cookie": f"tomato_client={token}"}
    assert (await browser.get("/api/client/usage", headers=late)).status_code == 401


async def test_who_cannot_sign_in(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    for secret in ("tmt_canary-not-a-key", "canary", SHADOW.secret, "a" * 32):
        refused = await sign_in(browser, secret)
        assert refused.status_code == 401, secret
        assert "canary" not in refused.text
    other_site = await browser.post(SESSION, json={"api_key": KEY_A.secret})
    assert other_site.status_code == 403
    assert (await browser.post(SESSION, json={"api_key": ""}, headers=DASHBOARD)).status_code == 422
    assert not browser.cookies
    for path in ("usage", "summary", "series", "requests", "spend", "keys"):
        assert (await browser.get(f"/api/client/{path}")).status_code == 401, path
    admin_page = await browser.get("/api/admin/teams", headers={"Cookie": "tomato_client=x"})
    assert admin_page.status_code == 401, "a client session is not a console session"


async def test_a_team_sees_only_its_own_figures(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_B.secret)
    summary = await get(browser, "summary")
    assert (summary["requests"], summary["total_ms"]["p50"], summary["fallbacks"]) == (2, 400, 1)
    series = await get(browser, "series")
    assert sum(bucket["requests"] for bucket in series["buckets"]) == 2
    page = await get(browser, "requests")
    assert {item["team_id"] for item in page["items"]} == {str(B)}
    assert [item["total_ms"] for item in page["items"]] == [300, 500]
    first = await get(browser, "requests", limit=1)
    after = await get(browser, "requests", limit=1, cursor=first["next_cursor"])
    assert [item["total_ms"] for item in first["items"] + after["items"]] == [300, 500]

    spend = await get(browser, "spend")
    assert Decimal(spend["total_inr"]) == Decimal("7.25"), "fixture mode, this day only"
    # Days are in the billing time zone, Asia/Kolkata, so this UTC day touches two of them.
    assert [(d["day"], Decimal(d["spend_inr"]), d["calls"]) for d in spend["days"]] == [
        ("2026-06-10", Decimal("7.25"), 2),
        ("2026-06-11", Decimal(0), 0),
    ]
    assert [m["model"] for m in spend["models"]] == ["openai/gpt-oss-20b", "gemini-3.8-flash"]
    two_days = await get(browser, "spend", **{"from": "2026-06-09T00:00:00Z"})
    assert [Decimal(d["spend_inr"]) for d in two_days["days"]] == [Decimal(100), Decimal("7.25"), 0]

    keys = await get(browser, "keys")
    assert [(k["prefix"], k["this_session"]) for k in keys] == [
        (KEY_B.prefix, True),
        (OLD_B.prefix, False),
    ]
    assert all("hash" not in name for k in keys for name in k)

    await sign_in(browser, KEY_A.secret)
    alpha = await get(browser, "spend")
    assert Decimal(alpha["total_inr"]) == Decimal(4), "settled and estimated, never reserved"
    assert (await get(browser, "summary"))["requests"] == 24


async def test_usage_is_this_months_ledger(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    usage = await get(browser, "usage")
    assert Decimal(usage["budget_inr"]) == Decimal(str(TeamConfig().monthly_budget_inr))
    assert usage["rpm"] == TeamConfig().rpm
    assert Decimal(usage["remaining_inr"]) <= Decimal(usage["budget_inr"])


async def test_ranges_are_checked(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    backwards = {"from": "2026-06-11T00:00:00Z", "to": "2026-06-10T00:00:00Z"}
    long = {"from": "2026-01-01T00:00:00Z", "to": "2026-06-10T00:00:00Z"}
    naive = {"from": "2026-06-10T00:00:00", "to": "2026-06-11T00:00:00Z"}
    for params in (backwards, long, naive):
        assert (await browser.get("/api/client/summary", params=params)).status_code == 422


async def test_revoking_the_key_ends_its_sessions(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, database = setup
    signed = await sign_in(browser, OLD_B.secret)
    assert signed.status_code == 200
    assert (await browser.get("/api/client/usage")).status_code == 200
    await sql(
        database,
        "UPDATE api_keys SET revoked_at = $1 WHERE id = $2",
        datetime.now(UTC) - timedelta(seconds=1),
        OLD_B_ID,
    )
    assert (await browser.get("/api/client/usage")).status_code == 401
    assert (await browser.get(SESSION)).json() is None
    assert (await sign_in(browser, OLD_B.secret)).status_code == 401


async def test_a_deactivated_team_is_signed_out(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, database = setup
    await sign_in(browser, KEY_A.secret)
    await sql(database, "UPDATE teams SET active = false WHERE id = $1", A)
    assert (await browser.get("/api/client/usage")).status_code == 401


ADMIN = {"Authorization": "Bearer " + "a" * 32}


async def patch(browser: httpx.AsyncClient, **config: Any) -> httpx.Response:
    return await browser.patch("/api/client/settings", json={"config": config}, headers=DASHBOARD)


async def test_a_client_lowers_its_limits_but_never_past_the_administrators(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, database = setup
    await sign_in(browser, KEY_A.secret)
    first = (await browser.get("/api/client/settings")).json()
    budget = Decimal(first["limits"]["monthly_budget_inr"])
    assert Decimal(first["config"]["monthly_budget_inr"]) == budget
    assert "openai/gpt-oss-20b" in first["models"]

    lowered = await patch(browser, monthly_budget_inr="10", rpm=5)
    assert lowered.status_code == 200, lowered.text
    assert Decimal(lowered.json()["config"]["monthly_budget_inr"]) == 10
    assert Decimal(lowered.json()["limits"]["monthly_budget_inr"]) == budget, "still the most"
    assert lowered.json()["config_version"] == first["config_version"] + 1
    back = await patch(browser, monthly_budget_inr=str(budget))
    assert back.status_code == 200, "back up to what the administrator set"

    for config in (
        {"monthly_budget_inr": str(budget + 1)},
        {"rpm": first["limits"]["rpm"] + 1},
        {"monthly_token_cap": None},
        {"monthly_token_cap": first["limits"]["monthly_token_cap"] + 1},
    ):
        refused = await patch(browser, **config)
        assert refused.status_code == 422, config
        assert "administrator" in refused.text
        assert "_" not in refused.json()["detail"], "named in words"
    too_much = await patch(browser, monthly_budget_inr=str(budget + 1))
    assert too_much.json()["detail"].startswith(
        f"The monthly budget can be at most {budget:,.0f} rupees"
    )
    unchanged = (await browser.get("/api/client/settings")).json()
    assert Decimal(unchanged["config"]["monthly_budget_inr"]) == budget

    # An administrator's change moves the most, and only for the limits it changed.
    await patch(browser, rpm=5)
    raised = await browser.patch(
        f"/api/admin/teams/{A}", json={"config": {"monthly_budget_inr": "900"}}, headers=ADMIN
    )
    assert raised.status_code == 200, raised.text
    now = (await browser.get("/api/client/settings")).json()
    assert Decimal(now["limits"]["monthly_budget_inr"]) == 900
    assert (now["config"]["rpm"], now["limits"]["rpm"]) == (5, first["limits"]["rpm"])
    assert (await patch(browser, monthly_budget_inr="900")).status_code == 200

    actors = await sql(
        database,
        "SELECT string_agg(DISTINCT actor, ',') FROM audit_log WHERE team_id = $1",
        A,
    )
    assert f"client {KEY_A.prefix}" in actors


async def test_a_client_changes_routing_and_cache_settings(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_B.secret)
    version = (await browser.get("/api/client/settings")).json()["config_version"]
    changed = await browser.patch(
        "/api/client/settings",
        json={
            "expected_version": version,
            "config": {
                "route_strategy": "fastest",
                "allowed_models": ["openai/gpt-oss-20b"],
                "blocked_topics": ["  Crypto  Tips "],
                "cache_enabled": False,
                "cache_ttl_seconds": 600,
                "cache_similarity_threshold": "0.9",
            },
        },
        headers=DASHBOARD,
    )
    assert changed.status_code == 200, changed.text
    config = changed.json()["config"]
    assert (config["route_strategy"], config["cache_enabled"]) == ("fastest", False)
    assert config["blocked_topics"] == ["crypto tips"]
    stale = await browser.patch(
        "/api/client/settings",
        json={"expected_version": version, "config": {"cache_enabled": True}},
        headers=DASHBOARD,
    )
    assert stale.status_code == 409
    assert (await patch(browser, allowed_models=["no-such-model"])).status_code == 422
    assert (await patch(browser, name="x")).status_code == 422, "settings only"
    other = await browser.patch(
        "/api/client/settings", json={"config": {"rpm": 1}, "active": False}, headers=DASHBOARD
    )
    assert other.status_code == 422, "a client cannot deactivate or rename its team"
    cleared = await browser.delete("/api/client/cache", headers=DASHBOARD)
    assert (cleared.status_code, cleared.json()) == (200, {"removed": 0})


async def test_changes_need_the_dashboard_header(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    keys = await get(browser, "keys")
    for method, path in (
        ("PATCH", "/api/client/settings"),
        ("POST", "/api/client/keys"),
        ("POST", f"/api/client/keys/{keys[0]['id']}/rotate"),
        ("DELETE", f"/api/client/keys/{keys[0]['id']}"),
        ("DELETE", "/api/client/cache"),
    ):
        refused = await browser.request(method, path, json={"config": {"rpm": 1}})
        assert refused.status_code == 403, (method, path)
    assert len(await get(browser, "keys")) == len(keys), "nothing changed"


async def test_a_client_manages_its_own_keys(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_B.secret)
    issued = await browser.post("/api/client/keys", headers=DASHBOARD)
    assert issued.status_code == 201, issued.text
    secret = issued.json()["api_key"]
    assert secret.startswith("tmt_") and issued.json()["prefix"] == secret[:12]

    # Another team's key is as unknown as one that does not exist.
    alpha = httpx.AsyncClient(transport=browser._transport, base_url="http://test")
    await sign_in(alpha, KEY_A.secret)
    for method, suffix in (("DELETE", ""), ("POST", "/rotate")):
        foreign = await alpha.request(
            method, f"/api/client/keys/{issued.json()['id']}{suffix}", headers=DASHBOARD
        )
        assert foreign.status_code == 404, (method, suffix)

    replaced = await browser.post(
        f"/api/client/keys/{OLD_B_ID}/rotate", json={"overlap_seconds": 3600}, headers=DASHBOARD
    )
    assert replaced.status_code == 201, replaced.text
    listed = {k["prefix"]: k for k in await get(browser, "keys")}
    assert listed[OLD_B.prefix]["revoked_at"] is not None, "stops after the overlap"

    newcomer = httpx.AsyncClient(transport=browser._transport, base_url="http://test")
    assert (await sign_in(newcomer, secret)).status_code == 200
    own = next(k for k in await get(browser, "keys") if k["this_session"])
    revoked = await browser.delete(f"/api/client/keys/{own['id']}", headers=DASHBOARD)
    assert revoked.status_code == 200
    assert (await browser.get("/api/client/usage")).status_code == 401, "its session ended"
    assert (await newcomer.get("/api/client/usage")).status_code == 200, "other keys go on"
    await alpha.aclose()
    await newcomer.aclose()
