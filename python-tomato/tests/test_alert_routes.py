"""Spend alert routes: a team sets its own alerts on the client dashboard, and an administrator
sees and switches them on the console. The signing secret is shown once and kept nowhere else."""

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import asyncpg
import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.app import create_app
from shared.config import ControlSettings
from shared.keys import generate_key
from shared.models import ApiKey, Team
from shared.teams import TeamConfig

pytestmark = pytest.mark.integration
DASHBOARD = {"X-Tomato-Client": "1"}
ADMIN = {"Authorization": "Bearer " + "a" * 32}
A, B = uuid.uuid4(), uuid.uuid4()
KEY_A, KEY_B = generate_key(), generate_key()
HOOK = "http://127.0.0.1:9/hook"  # private is allowed here: TOMATO_ENV=local


@pytest.fixture
async def setup(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    for name, value in {
        "TOMATO_DATABASE_URL": migrated_database,
        "TOMATO_REDIS_URL": redis_url,
        "TOMATO_PORT": "8000",
        "TOMATO_ADMIN_TOKEN": "a" * 32,
    }.items():
        monkeypatch.setenv(name, value)
    engine = create_async_engine(migrated_database)
    config = TeamConfig(monthly_budget_inr=Decimal(50)).model_dump()
    async with engine.begin() as db:
        await db.execute(
            insert(Team),
            [
                {"id": A, "name": "Alpha", "kind": "standard"} | config,
                {"id": B, "name": "Beta", "kind": "standard"} | config,
            ],
        )
        await db.execute(
            insert(ApiKey),
            [
                {
                    "id": uuid.uuid4(),
                    "team_id": team,
                    "prefix": key.prefix,
                    "key_hash": key.key_hash,
                }
                for team, key in ((A, KEY_A), (B, KEY_B))
            ],
        )
    await engine.dispose()
    app = create_app(ControlSettings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as browser,
    ):
        yield browser, migrated_database.replace("+asyncpg", "", 1)


async def sign_in(browser: httpx.AsyncClient, secret: str) -> None:
    reply = await browser.post("/api/client/session", json={"api_key": secret}, headers=DASHBOARD)
    assert reply.status_code == 200


async def test_a_client_sets_alerts_and_sees_its_secret_once(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    empty = (await browser.get("/api/client/alerts")).json()
    assert empty["setup"] == {
        "thresholds": [],
        "webhook_url": None,
        "has_secret": False,
        "enabled": True,
    }
    assert empty["recent"] == [] and empty["secret"] is None
    saved = await browser.put(
        "/api/client/alerts", json={"thresholds": [100, 80], "webhook_url": HOOK}, headers=DASHBOARD
    )
    assert saved.status_code == 200
    first = saved.json()
    assert first["setup"]["thresholds"] == [80, 100] and first["setup"]["has_secret"]
    assert first["secret"].startswith("whsec_")
    again = await browser.put(
        "/api/client/alerts", json={"thresholds": [90], "webhook_url": HOOK}, headers=DASHBOARD
    )
    assert again.json()["secret"] is None, "shown once"
    assert (await browser.get("/api/client/alerts")).json()["secret"] is None
    replaced = await browser.post("/api/client/alerts/secret", headers=DASHBOARD)
    assert replaced.status_code == 200
    assert replaced.json()["secret"].startswith("whsec_")
    assert replaced.json()["secret"] != first["secret"]
    test = await browser.post("/api/client/alerts/test", headers=DASHBOARD)
    assert test.status_code == 201
    assert test.json()["test"] is True and test.json()["state"] == "pending"
    recent = (await browser.get("/api/client/alerts")).json()["recent"]
    assert [(item["test"], item["threshold"]) for item in recent] == [(True, None)]


@pytest.mark.parametrize("thresholds", [[0], [101], [80, 80], [10, 20, 30, 40], [12.5], ["80"]])
async def test_thresholds_are_checked(
    setup: tuple[httpx.AsyncClient, str], thresholds: list[object]
) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    reply = await browser.put(
        "/api/client/alerts",
        json={"thresholds": thresholds, "webhook_url": HOOK},
        headers=DASHBOARD,
    )
    assert reply.status_code == 422


async def test_a_private_address_is_refused_in_plain_words(
    setup: tuple[httpx.AsyncClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOMATO_WEBHOOK_ALLOW_PRIVATE", "false")
    app = create_app(ControlSettings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as browser,
    ):
        await sign_in(browser, KEY_A.secret)
        reply = await browser.put(
            "/api/client/alerts",
            json={"thresholds": [80], "webhook_url": "https://127.0.0.1/hook"},
            headers=DASHBOARD,
        )
    assert reply.status_code == 422
    assert "private or reserved address" in reply.json()["detail"]


async def test_alert_changes_need_the_dashboard_header(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    body = {"thresholds": [80], "webhook_url": HOOK}
    assert (await browser.put("/api/client/alerts", json=body)).status_code == 403
    assert (await browser.post("/api/client/alerts/secret")).status_code == 403
    assert (await browser.post("/api/client/alerts/test")).status_code == 403


async def test_a_test_needs_an_address(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    reply = await browser.post("/api/client/alerts/test", headers=DASHBOARD)
    assert reply.status_code == 409 and "webhook address" in reply.json()["detail"]


async def test_a_team_sees_only_its_own_alerts(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    await browser.put(
        "/api/client/alerts", json={"thresholds": [80], "webhook_url": HOOK}, headers=DASHBOARD
    )
    await browser.post("/api/client/alerts/test", headers=DASHBOARD)
    await sign_in(browser, KEY_B.secret)
    other = (await browser.get("/api/client/alerts")).json()
    assert other["setup"]["thresholds"] == [] and other["recent"] == []


async def test_an_administrator_switches_a_team_off_and_sees_it_on_budgets(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, _ = setup
    await sign_in(browser, KEY_A.secret)
    await browser.put(
        "/api/client/alerts", json={"thresholds": [80], "webhook_url": HOOK}, headers=DASHBOARD
    )
    view = await browser.get(f"/api/admin/teams/{A}/alerts", headers=ADMIN)
    assert view.status_code == 200 and view.json()["setup"]["thresholds"] == [80]
    assert "secret" not in view.json()
    off = await browser.patch(
        f"/api/admin/teams/{A}/alerts", json={"enabled": False}, headers=ADMIN
    )
    assert off.status_code == 200 and off.json()["setup"]["enabled"] is False
    budgets = (await browser.get("/api/admin/metrics/budgets", headers=ADMIN)).json()
    alpha = next(team for team in budgets["teams"] if team["team_id"] == str(A))
    beta = next(team for team in budgets["teams"] if team["team_id"] == str(B))
    assert alpha["alerts"] == {"thresholds": [80], "enabled": False, "latest": None}
    assert beta["alerts"] is None
    client_view = (await browser.get("/api/client/alerts")).json()
    assert client_view["setup"]["enabled"] is False
    refused = await browser.post("/api/client/alerts/test", headers=DASHBOARD)
    assert refused.status_code == 409 and "administrator" in refused.json()["detail"]
    missing = await browser.get(f"/api/admin/teams/{uuid.uuid4()}/alerts", headers=ADMIN)
    assert missing.status_code == 404
    assert (await browser.get(f"/api/admin/teams/{A}/alerts")).status_code == 401


async def test_the_secret_never_reaches_the_audit_log_or_admin_view(
    setup: tuple[httpx.AsyncClient, str],
) -> None:
    browser, database = setup
    await sign_in(browser, KEY_A.secret)
    saved = await browser.put(
        "/api/client/alerts",
        json={"thresholds": [80], "webhook_url": "http://127.0.0.1:9/hook?token=abc"},
        headers=DASHBOARD,
    )
    secret = saved.json()["secret"]
    await browser.post("/api/client/alerts/secret", headers=DASHBOARD)
    admin = (await browser.get(f"/api/admin/teams/{A}/alerts", headers=ADMIN)).text
    assert secret not in admin
    db = await asyncpg.connect(database)
    try:
        rows = await db.fetch("SELECT actor, action, detail::text FROM audit_log ORDER BY id")
    finally:
        await db.close()
    actions = [(row["actor"].split()[0], row["action"]) for row in rows]
    assert ("client", "alerts.saved") in actions and ("client", "alerts.secret_replaced") in actions
    for row in rows:
        assert secret not in row["detail"] and "token=abc" not in row["detail"]
        assert "whsec_" not in row["detail"]
    saved_detail = next(row["detail"] for row in rows if row["action"] == "alerts.saved")
    assert '"host": "127.0.0.1"' in saved_detail


async def test_the_budgets_report_can_show_one_team(setup: tuple[httpx.AsyncClient, str]) -> None:
    browser, _ = setup
    one = await browser.get("/api/admin/metrics/budgets", params={"team_id": str(B)}, headers=ADMIN)
    assert one.status_code == 200
    assert [team["team_id"] for team in one.json()["teams"]] == [str(B)]
    both = await browser.get("/api/admin/metrics/budgets", params={"limit": 1}, headers=ADMIN)
    assert len(both.json()["teams"]) == 1, "without a team, the limit still applies"
