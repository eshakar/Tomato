"""Signing in to the console, and what a browser session may do."""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from tests.platforms import ADMIN_TOKEN, Platform, bearer

pytestmark = pytest.mark.integration
SESSION = "/api/admin/session"
TEAMS = "/api/admin/teams"
CONSOLE = {"X-Tomato-Console": "1"}


async def sign_in(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post(SESSION, json={"token": ADMIN_TOKEN} | body, headers=CONSOLE)


async def test_signing_in_and_out(platform: Platform) -> None:
    browser = platform.public
    assert (await browser.get(SESSION)).json() is None
    signed = await sign_in(browser, name="Asha")
    assert signed.status_code == 201, signed.text
    assert (signed.json()["name"], signed.json()["read_only"]) == ("Asha", False)
    cookie = signed.headers["set-cookie"]
    for part in ("HttpOnly", "SameSite=strict", "Path=/api/admin", "Max-Age=28800"):
        assert part in cookie
    assert "Secure" not in cookie, "local pages use plain http"
    assert ADMIN_TOKEN not in cookie + signed.text

    assert (await browser.get(TEAMS)).status_code == 200
    made = await browser.post(TEAMS, json={"name": "t"}, headers=CONSOLE)
    assert made.status_code == 201
    [entry] = (await browser.get(f"/api/admin/audit?team_id={made.json()['id']}")).json()
    assert entry["actor"] == "Asha (console)"

    stolen = browser.cookies.get("tomato_session")
    assert stolen
    stored = await platform.sql("SELECT encode(token_hash, 'escape') FROM admin_sessions")
    assert stolen not in stored
    assert (await browser.delete(SESSION, headers=CONSOLE)).status_code == 204
    late = {"Cookie": f"tomato_session={stolen}"}
    assert (await browser.get(TEAMS, headers=late)).status_code == 401, "ended on the server too"


async def test_a_wrong_token_or_another_site_cannot_sign_in(platform: Platform) -> None:
    browser = platform.public
    wrong = await sign_in(browser, token="canary-wrong")
    assert (wrong.status_code, "canary" in wrong.text) == (401, False)
    other_site = await browser.post(SESSION, json={"token": ADMIN_TOKEN})
    assert other_site.status_code == 403
    assert (await sign_in(browser, name="<b>x</b>")).status_code == 422
    assert not browser.cookies


async def test_changes_need_the_console_header(platform: Platform) -> None:
    browser = platform.public
    await sign_in(browser)
    assert (await browser.post(TEAMS, json={"name": "t"})).status_code == 403
    assert (await browser.delete(SESSION)).status_code == 403
    bad = await browser.get(TEAMS, headers=bearer("wrong"))
    assert bad.status_code == 401, "a good cookie does not excuse a wrong token"
    basic = await browser.get(TEAMS, headers={"Authorization": "Basic eDp5"})
    assert basic.status_code == 401


async def test_a_read_only_session_changes_nothing(platform: Platform) -> None:
    browser = platform.public
    await sign_in(browser, read_only=True)
    url, _ = await platform.team()
    assert (await browser.get(url)).status_code == 200
    for method, path in (("POST", TEAMS), ("PATCH", url), ("POST", f"{url}/keys")):
        refused = await browser.request(method, path, json={}, headers=CONSOLE)
        assert refused.status_code == 403, (method, path)
        assert "read-only" in refused.json()["detail"]


async def test_an_expired_session_is_over(platform: Platform) -> None:
    browser = platform.public
    await sign_in(browser)
    await platform.sql("UPDATE admin_sessions SET expires_at = now()")
    assert (await browser.get(TEAMS)).status_code == 401
    assert (await browser.get(SESSION)).json() is None


async def test_the_cookie_is_secure_behind_https(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    browser = (await start_platform()).public
    headers = CONSOLE | {"X-Forwarded-Proto": "https"}
    signed = await browser.post(SESSION, json={"token": ADMIN_TOKEN}, headers=headers)
    assert "Secure" in signed.headers["set-cookie"]


async def test_budgets_put_the_team_closest_to_its_limit_first(platform: Platform) -> None:
    for name, budget in (("roomy", 500), ("none", 0), ("off", 0), ("tight", 10)):
        config = {"monthly_budget_inr": budget}
        await platform.admin.post(TEAMS, json={"name": name, "config": config})
    await platform.sql("UPDATE teams SET active = false WHERE name = 'off'")
    await platform.sql(
        "INSERT INTO spend_accounts SELECT id, 'fixture', "
        "date_trunc('month', now() AT TIME ZONE 'Asia/Kolkata')::date, 1, 0, 5, 0 FROM teams "
        "WHERE name IN ('roomy', 'tight')"
    )
    seen = (await platform.admin.get("/api/admin/metrics/budgets")).json()["teams"]
    assert [team["team_name"] for team in seen] == ["none", "tight", "roomy"]
    assert Decimal(seen[1]["remaining_inr"]) == 4
    assert [round(team["used"], 3) for team in seen] == [1, 0.6, 0.012]


async def test_the_catalogue_has_todays_prices(platform: Platform) -> None:
    seen = (await platform.admin.get("/api/admin/catalog")).json()
    assert {model["provider"] for model in seen["models"]} == {"openai", "gemini"}
    assert all(Decimal(model["input_inr_per_million"]) > 0 for model in seen["models"])


async def test_changing_the_admin_token_ends_every_session(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    before = (await start_platform()).public
    await sign_in(before)
    assert (await before.get(TEAMS)).status_code == 200
    after = (await start_platform(TOMATO_ADMIN_TOKEN="another-token-" + "b" * 32)).public
    cookie = {"Cookie": f"tomato_session={before.cookies.get('tomato_session')}"}
    assert (await after.get(TEAMS, headers=cookie)).status_code == 401
