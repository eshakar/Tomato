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
