"""Read-only MCP tools for aggregate spend and latency, answered by the control API.

The tools only ask the control API's metric routes, with a token that can do nothing else, and
return aggregates: no prompt, reply, request ID or SQL can pass through them, because the routes
they call have none to give. Days are calendar days in the billing time zone (see periods.py).
"""

import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from apps.metrics_mcp.periods import Period, PeriodError, read_period, today_in

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
PERIOD = Field(
    description="`today`, `yesterday`, `last 7 days`, a date such as 2026-12-21, or two dates "
    "such as 2026-12-01..2026-12-21. Calendar days in the billing time zone, Asia/Kolkata."
)
INSTRUCTIONS = (
    "Tomato's spending and latency, read-only. Spending comes from the usage ledger and latency "
    "from request traces. Days are Asia/Kolkata calendar days unless the answer's window says "
    "otherwise. Say whether figures come from fixture (made-up) or real providers."
)


class RoleError(RuntimeError):
    """The credential is missing, wrong, or allowed to do more than read metrics."""


class Window(BaseModel):
    period: str = Field(description="The calendar days covered, in words")
    first_day: date
    last_day: date
    timezone: str
    from_utc: datetime = Field(description="Included")
    to_utc: datetime = Field(description="Not included")
    provider_mode: str = Field(description="fixture: made-up replies and prices; real: providers")
    incomplete: bool = Field(description="The last day has not ended yet")


class TeamSpending(BaseModel):
    rank: int
    team_id: str
    team_name: str
    team_kind: str = Field(description="standard, evaluator, eval run or refund agent")
    spend_inr: str = Field(description="Exact, in rupees")
    estimated_inr: str = Field(description="Part of spend_inr that no provider confirmed")
    tokens: int
    calls: int


class SpendAnswer(BaseModel):
    answer: str
    window: Window
    total_inr: str = Field(description="All teams, whatever the limit")
    teams: list[TeamSpending] = Field(description="Highest spending first")
    source: str = "The usage ledger: settled and estimated charges, by when each was charged."


class Latency(BaseModel):
    count: int
    p50_ms: float | None
    p95_ms: float | None


class LatencyAnswer(BaseModel):
    answer: str
    window: Window
    team_id: str | None
    requests: int
    ok: int
    failed: int
    refused: int
    error_rate: float | None
    error_rate_basis: str
    total_ms: Latency = Field(description="Requests that ended ok, up to their last byte")
    uncached_total_ms: Latency = Field(description="The same without cache hits")
    first_token_ms: Latency = Field(description="Streams that ended ok")
    cache_hit_rate: float | None
    source: str = "Request traces, which hold no prompt or reply."


class ModelLatency(BaseModel):
    provider: str
    model: str
    calls: int
    failed: int
    error_rate: float | None
    p50_ms: float | None
    p95_ms: float | None
    paused_now: bool = Field(description="Whether its breaker is open now, whatever the window")


class ProviderAnswer(BaseModel):
    window: Window
    models: list[ModelLatency]
    error_rate_basis: str
    source: str = "Request traces, counting calls to each provider."


def _inr(value: Decimal) -> str:
    return f"INR {value.quantize(Decimal('0.0001'), ROUND_HALF_UP)}"


def _latency(value: dict[str, Any]) -> Latency:
    return Latency(count=value["count"], p50_ms=value["p50"], p95_ms=value["p95"])


def spend_sentence(teams: list[TeamSpending], window: Window) -> str:
    when = window.period + (" (the last day is not over)" if window.incomplete else "")
    if not teams or Decimal(teams[0].spend_inr) == 0:
        return f"No team was charged anything in {when}."
    top = Decimal(teams[0].spend_inr)
    tied = [team.team_name for team in teams if Decimal(team.spend_inr) == top]
    if len(tied) > 1:
        return f"{', '.join(tied)} tied for the most in {when}, {_inr(top)} each."
    calls = f"{teams[0].calls} call" + ("" if teams[0].calls == 1 else "s")
    return f"{teams[0].team_name} spent the most in {when}: {_inr(top)} in {calls}."


class Control:
    """The control API's metric routes, with the reader token."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def get(self, path: str, params: dict[str, str] | None = None) -> Any:
        try:
            response = await self.http.get(path, params=params)
        except httpx.HTTPError:
            raise ToolError(f"Could not reach the control API at {self.http.base_url}") from None
        if response.status_code in (401, 403):
            raise ToolError("The control API refused the metrics reader token")
        if response.status_code == 404:
            raise ToolError("No team has that ID")
        if response.status_code == 422:
            detail = response.json().get("detail") if _is_json(response) else None
            raise ToolError(f"The control API refused the request: {str(detail)[:300]}")
        if response.status_code >= 400 and response.status_code != 503:
            raise ToolError(f"The control API answered with HTTP {response.status_code}")
        return response.json()


def _is_json(response: httpx.Response) -> bool:
    return str(response.headers.get("content-type", "")).startswith("application/json")


async def check_role(control: Control) -> None:
    """Refuses to serve with a missing or wrong token, or with one that could change things."""
    try:
        found = await control.get("/api/admin/role")
    except ToolError as error:
        raise RoleError(str(error)) from None
    if found.get("role") != "metrics reader" or found.get("can_change") is not False:
        raise RoleError(
            "This server only runs with the metrics reader token, not with a credential that has "
            f"the role {found.get('role')!r}, so that an MCP client can never change anything. "
            "Set TOMATO_METRICS_READER_TOKEN."
        )


def create_server(control: Control, zone: ZoneInfo, now: Any = None) -> MCPServer:
    """`now` returns the current instant; tests fix it."""
    server = MCPServer("tomato-metrics", instructions=INSTRUCTIONS, log_level="WARNING")

    def period_of(text: str) -> Period:
        try:
            return read_period(text, today_in(zone, now() if now else None), zone)
        except PeriodError as error:
            raise ToolError(str(error)) from None

    async def window_of(period: Period) -> Window:
        health = await control.get("/api/health")
        return Window(
            period=period.describe(),
            first_day=period.first,
            last_day=period.last,
            timezone=zone.key,
            from_utc=period.start,
            to_utc=period.end,
            provider_mode=str(health.get("provider_mode", "unknown")),
            incomplete=period.last >= today_in(zone, now() if now else None),
        )

    def span(period: Period, team_id: str | None = None) -> dict[str, str]:
        params = {"from": period.start.isoformat(), "to": period.end.isoformat()}
        if team_id is not None:
            try:
                params["team_id"] = str(uuid.UUID(team_id))
            except ValueError:
                raise ToolError("team_id must be a team's ID, as spend_by_team gives it") from None
        return params

    @server.tool(title="Spending by team", annotations=READ_ONLY)
    async def spend_by_team(
        period: Annotated[str, PERIOD] = "yesterday",
        limit: Annotated[int, Field(ge=1, le=50, description="How many teams to list")] = 10,
    ) -> SpendAnswer:
        """Which teams spent the most in a period, from the ledger. Answers questions such as
        "Which team spent the most yesterday?"."""
        days = period_of(period)
        window = await window_of(days)
        found = await control.get("/api/admin/metrics/spend", span(days) | {"limit": str(limit)})
        teams = [
            TeamSpending(
                rank=rank,
                team_id=row["team_id"],
                team_name=row["team_name"],
                team_kind=row["team_kind"].replace("_", " "),
                spend_inr=str(Decimal(str(row["spend_inr"]))),
                estimated_inr=str(Decimal(str(row["estimated_inr"]))),
                tokens=row["spend_tokens"],
                calls=row["calls"],
            )
            for rank, row in enumerate(found["teams"], 1)
        ]
        return SpendAnswer(
            answer=spend_sentence(teams, window),
            window=window,
            total_inr=str(Decimal(str(found["total_inr"]))),
            teams=teams,
        )

    @server.tool(title="Latency and errors", annotations=READ_ONLY)
    async def latency_summary(
        period: Annotated[str, PERIOD] = "yesterday",
        team_id: Annotated[str | None, Field(description="One team only. Default: all")] = None,
    ) -> LatencyAnswer:
        """How fast requests were answered (p50 and p95), and how many failed, in a period."""
        days = period_of(period)
        window = await window_of(days)
        found = await control.get("/api/admin/metrics/summary", span(days, team_id))
        total = _latency(found["total_ms"])
        if found["requests"] == 0:
            answer = f"There were no requests in {window.period}."
        else:
            answer = (
                f"{found['requests']} requests in {window.period}; half of those answered took "
                f"under {total.p50_ms} ms and 95% under {total.p95_ms} ms."
            )
        return LatencyAnswer(
            answer=answer,
            window=window,
            team_id=team_id,
            requests=found["requests"],
            ok=found["ok"],
            failed=found["failed"],
            refused=found["refused"],
            error_rate=found["error_rate"],
            error_rate_basis=found["error_rate_basis"],
            total_ms=total,
            uncached_total_ms=_latency(found["uncached_total_ms"]),
            first_token_ms=_latency(found["first_token_ms"]),
            cache_hit_rate=found["cache_hit_rate"],
        )

    @server.tool(title="Latency by model", annotations=READ_ONLY)
    async def provider_latency(period: Annotated[str, PERIOD] = "yesterday") -> ProviderAnswer:
        """Each provider model's calls, failures and p50 and p95 duration in a period."""
        days = period_of(period)
        window = await window_of(days)
        found = await control.get("/api/admin/metrics/providers", span(days))
        return ProviderAnswer(
            window=window,
            error_rate_basis=found["error_rate_basis"],
            models=[
                ModelLatency(
                    provider=row["provider"],
                    model=row["model"],
                    calls=row["calls"],
                    failed=row["failed"],
                    error_rate=row["error_rate"],
                    p50_ms=row["duration_ms"]["p50"],
                    p95_ms=row["duration_ms"]["p95"],
                    paused_now=row["breaker"] == "open",
                )
                for row in found["models"]
            ],
        )

    return server
