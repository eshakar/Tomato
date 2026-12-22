# Metrics over MCP

`python -m apps.metrics_mcp` is a read-only [Model Context Protocol](https://modelcontextprotocol.io) server. An MCP client (Claude Desktop, Claude Code or any other) starts it over stdio on an operator's machine, and can then ask questions such as "Which team spent the most yesterday?".

## What it can and cannot do

| Tool | Answers from | Returns |
|---|---|---|
| `spend_by_team(period, limit)` | `GET /api/admin/metrics/spend`, the usage ledger | Teams ranked by spend, the total, a one-line answer (ties and "nothing charged" said plainly) |
| `latency_summary(period, team_id)` | `GET /api/admin/metrics/summary`, request traces | Request counts, error rate, p50 and p95 of total and first-token time, cache hit rate |
| `provider_latency(period)` | `GET /api/admin/metrics/providers` | Each model's calls, failures, p50 and p95 duration |

- Every tool is marked read-only, not destructive and idempotent. None takes SQL, a column name or free text other than the period.
- The server never sees a prompt, a reply, a request ID or a key: the three routes it calls return aggregates only, and its token can call nothing else.
- Every answer carries its **window**: the calendar days, the time zone, the exact UTC instants (`from` included, `to` not), whether the last day is still running, and whether the figures come from `fixture` or `real` providers.

## Periods are calendar days in Asia/Kolkata

A period is `today`, `yesterday`, `last 7 days`, a date (`2026-12-21`) or two dates (`2026-12-01..2026-12-21`), up to 92 days. Days are calendar days in `TOMATO_BILLING_TIMEZONE`, Asia/Kolkata by default. "Yesterday" asked on 22 December is 21 December 00:00 to 24:00 IST, which is `2026-12-20T18:30:00Z` to `2026-12-21T18:30:00Z`. A charge at 23:59 IST counts on its day; one at 00:01 IST the next day does not ([tests](../python-tomato/tests/test_metrics_mcp.py)).

## The metrics reader role

The control API accepts an optional second token, `TOMATO_METRICS_READER_TOKEN` (32+ characters, different from the admin token). With it, a caller may only `GET /api/admin/metrics/*` and `GET /api/admin/role`. Anything else gets 403 "The metrics reader can only read metrics". `GET /api/admin/role` says which role a credential has.

At startup the server asks `/api/admin/role` and exits unless the answer is `metrics reader` with `can_change: false`. Given the admin token by mistake, it refuses to run, so an MCP client can never change a team, a key or a budget through it.

## Setup

1. Give the control API a reader token. `scripts\dev.ps1` makes one in `.local/metrics-reader-token` if none is set. Elsewhere, set `TOMATO_METRICS_READER_TOKEN` (or `TOMATO_METRICS_READER_TOKEN_FILE`) for the control service only.
2. Add the server to the MCP client. Point at the token file rather than pasting the token into the client's settings:

```json
{
  "mcpServers": {
    "tomato-metrics": {
      "command": "C:\\Users\\Public\\Documents\\Tomato\\python-tomato\\.venv\\Scripts\\python.exe",
      "args": ["-m", "apps.metrics_mcp"],
      "env": {
        "PYTHONPATH": "C:\\Users\\Public\\Documents\\Tomato\\python-tomato",
        "TOMATO_CONTROL_URL": "http://127.0.0.1:8080",
        "TOMATO_METRICS_READER_TOKEN_FILE": "C:\\Users\\Public\\Documents\\Tomato\\.local\\metrics-reader-token"
      }
    }
  }
}
```

`TOMATO_CONTROL_URL` must be `https://` unless it is this machine. `TOMATO_MCP_TIMEOUT_SECONDS` (default 15) bounds each call to the control API.

## Demonstration

```powershell
powershell -ExecutionPolicy Bypass -File scripts\mcp-demo.ps1 -BaseUrl http://127.0.0.1:8080
```

It starts the server over stdio as a client would, lists the tools, asks `spend_by_team(period="yesterday")` and `latency_summary`, then starts the server again with the admin token and shows that it refuses. `-Period today` asks about today instead. No token is printed.

## Limits

- The MCP Python SDK is version 2.4.0, released 18 December 2026. Tests cover both protocol eras it speaks: the 2026-07-28 revision without an initialize handshake, and the earlier ones with it (`mode="legacy"`).
- Spend comes from the ledger in the control API's provider mode only; the window says which.
- Compose and the deployment do not set a reader token, so the role is off there until an operator adds one.
- Not yet tried with a desktop MCP client such as Claude Desktop; the tests and the demo use the SDK's own client.
