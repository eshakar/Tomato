"""The read-only MCP server: Kolkata calendar days, the reader role, and its tools against the real
control API. Teams and amounts are made up."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp import Client
from pydantic import ValidationError
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.app import create_app
from apps.metrics_mcp.periods import PeriodError, read_period, today_in
from apps.metrics_mcp.server import (
    Control,
    RoleError,
    TeamSpending,
    Window,
    check_role,
    create_server,
    spend_sentence,
)
from shared.config import ControlSettings, MetricsMcpSettings
from shared.models import Team, UsageEntry
from shared.teams import TeamConfig
from tests.test_reports import entry

KOLKATA = ZoneInfo("Asia/Kolkata")
ADMIN = "admin-token-" + "a" * 32
READER = "reader-token-" + "r" * 32
# 11:30 in Kolkata on 11 June, so "yesterday" is 10 June there: 9 June 18:30 to 10 June 18:30 UTC.
NOW = datetime(2026, 6, 11, 6, tzinfo=UTC)
NORTH, SOUTH, EAST = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# Periods


def test_yesterday_is_a_kolkata_calendar_day() -> None:
    late_evening_utc = datetime(2026, 12, 21, 20, tzinfo=UTC)  # already 22 December in Kolkata
    today = today_in(KOLKATA, late_evening_utc)
    assert today == date(2026, 12, 22)
    period = read_period("yesterday", today, KOLKATA)
    assert (period.first, period.last) == (date(2026, 12, 21),) * 2
    assert period.start == at("2026-12-20T18:30:00")
    assert period.end == at("2026-12-21T18:30:00")
    assert period.describe() == "2026-12-21, Asia/Kolkata calendar days"


@pytest.mark.parametrize(
    ("text", "first", "last"),
    [
        ("today", "2026-12-22", "2026-12-22"),
        (" Yesterday ", "2026-12-21", "2026-12-21"),
        ("last 7 days", "2026-12-16", "2026-12-22"),
        ("last 1 day", "2026-12-22", "2026-12-22"),
        ("2026-12-01", "2026-12-01", "2026-12-01"),
        ("2026-12-01..2026-12-21", "2026-12-01", "2026-12-21"),
        ("2026-12-01 to 2026-12-21", "2026-12-01", "2026-12-21"),
    ],
)
def test_periods_that_can_be_read(text: str, first: str, last: str) -> None:
    period = read_period(text, date(2026, 12, 22), KOLKATA)
    assert (period.first.isoformat(), period.last.isoformat()) == (first, last)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("last week", "Give `today`"),
        ("2026-13-01", "is not a date"),
        ("2026-12-21..2026-12-01", "must not be after"),
        ("2026-12-23", "has not started yet"),
        ("last 0 days", "at least 1"),
        ("last 93 days", "at most 92 days"),
        ("2026-01-01..2026-12-22", "at most 92 days"),
        ("1; DROP TABLE teams", "Give `today`"),
    ],
)
def test_periods_that_are_refused(text: str, problem: str) -> None:
    with pytest.raises(PeriodError, match=problem):
        read_period(text, date(2026, 12, 22), KOLKATA)


# Answers


def test_ties_and_nothing_are_said_plainly() -> None:
    window = Window(
        period="2026-06-10, Asia/Kolkata calendar days",
        first_day=date(2026, 6, 10),
        last_day=date(2026, 6, 10),
        timezone="Asia/Kolkata",
        from_utc=at("2026-06-09T18:30:00"),
        to_utc=at("2026-06-10T18:30:00"),
        provider_mode="fixture",
        incomplete=False,
    )

    def team(name: str, spend: str, calls: int = 2) -> TeamSpending:
        return TeamSpending(
            rank=1, team_id=str(uuid.uuid4()), team_name=name, team_kind="standard",
            spend_inr=spend, estimated_inr="0", tokens=10, calls=calls,
        )  # fmt: skip

    assert spend_sentence([team("a", "2.5"), team("b", "2.50"), team("c", "1")], window) == (
        "a, b tied for the most in 2026-06-10, Asia/Kolkata calendar days, INR 2.5000 each."
    )
    assert spend_sentence([team("a", "0")], window).startswith("No team was charged anything")
    assert spend_sentence([], window).startswith("No team was charged anything")
    late = window.model_copy(update={"incomplete": True})
    assert spend_sentence([team("a", "1")], late) == (
        "a spent the most in 2026-06-10, Asia/Kolkata calendar days (the last day is not over): "
        "INR 1.0000 in 2 calls."
    )


# Settings


def test_settings_need_the_reader_token_and_https_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TOMATO_METRICS_READER_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        MetricsMcpSettings()
    monkeypatch.setenv("TOMATO_METRICS_READER_TOKEN", READER)
    assert MetricsMcpSettings().billing_timezone == "Asia/Kolkata"
    monkeypatch.setenv("TOMATO_CONTROL_URL", "http://tomato.example.com")
    with pytest.raises(ValidationError, match="must use https"):
        MetricsMcpSettings()
    monkeypatch.setenv("TOMATO_CONTROL_URL", "https://tomato.example.com")
    monkeypatch.setenv("TOMATO_BILLING_TIMEZONE", "Mars/Olympus")
    with pytest.raises(ValidationError, match="not a known time zone"):
        MetricsMcpSettings()


def test_the_reader_token_must_differ_from_the_admin_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in {
        "TOMATO_DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1/db",
        "TOMATO_REDIS_URL": "redis://127.0.0.1:6379/0",
        "TOMATO_PORT": "8000",
        "TOMATO_ADMIN_TOKEN": ADMIN,
        "TOMATO_METRICS_READER_TOKEN": ADMIN,
    }.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match="must differ"):
        ControlSettings()


# Against the real control API


@pytest.fixture
async def control(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[Any]:
    for name, value in {
        "TOMATO_DATABASE_URL": migrated_database,
        "TOMATO_REDIS_URL": redis_url,
        "TOMATO_PORT": "8000",
        "TOMATO_ADMIN_TOKEN": ADMIN,
        "TOMATO_METRICS_READER_TOKEN": READER,
    }.items():
        monkeypatch.setenv(name, value)
    engine = create_async_engine(migrated_database)
    async with engine.begin() as db:
        config = TeamConfig().model_dump()
        names = ((NORTH, "north"), (SOUTH, "south"), (EAST, "east"))
        await db.execute(
            insert(Team), [{"id": t, "name": n, "kind": "standard"} | config for t, n in names]
        )
        await db.execute(
            insert(UsageEntry),
            [
                entry(NORTH, "5", at=at("2026-06-10T18:29:00")),  # 23:59 on 10 June in Kolkata
                entry(SOUTH, "3", at=at("2026-06-09T18:31:00")),  # 00:01 on 10 June in Kolkata
                entry(SOUTH, "50", at=at("2026-06-09T18:29:00")),  # 23:59 on 9 June: not counted
                entry(EAST, "40", at=at("2026-06-10T18:31:00")),  # 00:01 on 11 June: not counted
            ],
        )
    await engine.dispose()
    app = create_app(ControlSettings())
    transport = httpx.ASGITransport(app)

    def client(token: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        )

    async with app.router.lifespan_context(app), client(READER) as reader, client(ADMIN) as admin:
        yield reader, admin


pytestmark_integration = pytest.mark.integration


@pytestmark_integration
async def test_the_reader_reads_metrics_and_nothing_else(control: Any) -> None:
    reader, admin = control
    assert (await reader.get("/api/admin/role")).json() == {
        "role": "metrics reader",
        "can_change": False,
    }
    assert (await admin.get("/api/admin/role")).json() == {"role": "admin", "can_change": True}
    for path in ("/metrics/spend", "/metrics/summary", "/metrics/providers", "/metrics/budgets"):
        assert (await reader.get(f"/api/admin{path}")).status_code == 200, path
    for method, path in [
        ("GET", "/api/admin/teams"),
        ("GET", "/api/admin/traces"),
        ("GET", "/api/admin/audit"),
        ("POST", "/api/admin/teams"),
        ("PATCH", f"/api/admin/teams/{NORTH}"),
        ("DELETE", f"/api/admin/teams/{NORTH}/cache"),
    ]:
        refused = await reader.request(method, path, json={"name": "x"})
        assert refused.status_code == 403, (method, path, refused.text)
        assert refused.json()["detail"] == "The metrics reader can only read metrics"
    # A method no metric route has is refused before any credential is looked at.
    assert (await reader.post("/api/admin/metrics/spend")).status_code == 405
    wrong = await reader.get("/api/admin/metrics/spend", headers={"Authorization": "Bearer x" * 9})
    assert wrong.status_code == 401


@pytestmark_integration
async def test_the_server_refuses_the_admin_token(control: Any) -> None:
    _, admin = control
    with pytest.raises(
        RoleError,
        match="only runs with the metrics reader token, not with a credential that has the role",
    ):
        await check_role(Control(admin))
    await check_role(Control(control[0]))


@pytestmark_integration
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_which_team_spent_the_most_yesterday(control: Any, mode: Any) -> None:
    server = create_server(Control(control[0]), KOLKATA, now=lambda: NOW)
    async with Client(server, mode=mode) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == {"spend_by_team", "latency_summary", "provider_latency"}
        for tool in tools.values():
            assert tool.annotations is not None and tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
        result = await client.call_tool("spend_by_team", {"period": "yesterday"})
    assert not result.is_error
    answer = result.structured_content
    assert answer is not None
    assert answer["answer"] == (
        "north spent the most in 2026-06-10, Asia/Kolkata calendar days: INR 5.0000 in 1 call."
    )
    assert [(t["team_name"], Decimal(t["spend_inr"])) for t in answer["teams"]] == [
        ("north", Decimal(5)),
        ("south", Decimal(3)),
    ], "east's 40 and south's 50 fall on other Kolkata days"
    window = answer["window"]
    assert (window["from_utc"], window["to_utc"]) == (
        "2026-06-09T18:30:00Z",
        "2026-06-10T18:30:00Z",
    )
    assert (window["provider_mode"], window["incomplete"]) == ("fixture", False)
    assert Decimal(answer["total_inr"]) == 8


@pytestmark_integration
async def test_ties_errors_and_other_tools(control: Any) -> None:
    server = create_server(Control(control[0]), KOLKATA, now=lambda: NOW)
    async with Client(server) as client:
        none = await client.call_tool("spend_by_team", {"period": "2026-06-01"})
        assert none.structured_content is not None
        assert none.structured_content["answer"].startswith("No team was charged anything")
        bad = await client.call_tool("spend_by_team", {"period": "last fortnight"})
        assert bad.is_error and "Give `today`" in str(bad.content)
        team = await client.call_tool(
            "latency_summary", {"period": "yesterday", "team_id": "not-an-id"}
        )
        assert team.is_error and "team_id must be" in str(team.content)
        missing = await client.call_tool(
            "latency_summary", {"period": "yesterday", "team_id": str(uuid.uuid4())}
        )
        assert missing.is_error and "No team has that ID" in str(missing.content)
        latency = await client.call_tool("latency_summary", {"period": "today"})
        assert latency.structured_content is not None
        assert latency.structured_content["window"]["incomplete"] is True
        assert latency.structured_content["answer"].startswith("There were no requests")
        models = await client.call_tool("provider_latency", {"period": "last 7 days"})
        assert not models.is_error
    text = str(none.content) + str(latency.content) + str(models.content)
    assert READER not in text and ADMIN not in text
