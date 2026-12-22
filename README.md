# Tomato AI Platform

An OpenAI-compatible gateway with routing, guardrails, rupee budgets, traces and evals, plus a refund agent built on it.

**Status: Phase 09 of 12.** A refund agent looks up mock orders, applies a refund policy and issues a refund only after the customer confirms it. Teams can store versioned prompts, promote and roll them back, and compare them on labelled cases. Chat completions work through OpenAI and Gemini adapters, with streaming, tools, routing by cost, speed or quality, and automatic fallback. Personal details are redacted, blocked topics refused, and JSON schema replies checked. All of this is tested offline, not yet against the live providers. Requests a minute, monthly tokens and monthly rupees are limited, and every provider call is recorded in a ledger. Simple questions that were already answered come from a semantic cache. Every chat request leaves a trace without its content, and admin endpoints turn traces into latency, error and spending figures. See [docs/progress.md](docs/progress.md).

## Quickstart on Windows

You need Python 3.12 and Node.js 24. Run these from the repository root.

### Without Docker

Install pinned tools into `.tools`, install dependencies and build the UI:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

Start everything, then open http://127.0.0.1:8080. Ctrl+C stops it.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

Sign in with the admin token, which a local run keeps in `.local\admin-token`. To copy it:

```powershell
Get-Content .local\admin-token | Set-Clipboard
```

In a second terminal, check it through the public address:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
```

This mode uses a real embedded PostgreSQL with pgvector, but an in-memory **fake** Redis and a small stand-in for the Caddy proxy. It also uses ports 8101 to 8107 on loopback.

To turn on the evaluator hooks, set this before starting:

```powershell
$env:TOMATO_EVAL_ENABLED = 'true'
```

Then check teams, keys and hooks. Use `-Hooks off` if you left the setting alone. This creates test teams.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\contract.ps1 -Hooks on
```

Check chat completions with the official OpenAI SDK. This is free and offline:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1
```

Compare two example prompts on two models. In this mode the answers are made up, so the scores mean nothing:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evals.ps1
```

Try the refund agent with an eligible order confirmed twice, a denied order, an unclear request and a hostile order note. All customers and orders are invented:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\refunds.ps1
```

Drive the console in Microsoft Edge. This needs the evaluator hooks, and creates test teams:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\e2e.ps1
```

Without a `.env` file, the admin token and the refund agent's key are generated into `.local`, which Git ignores.

### With Docker Desktop

If you already have a `.env` from an earlier version, the first command only adds the refund agent's key to it.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\init-env.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 up --build --wait
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 down
```

## Checks

```powershell
powershell -ExecutionPolicy Bypass -File scripts\check.ps1
```

This runs lockfile, format, lint, type and test checks for Python, then lint, types and build for the UI. It needs no credentials. Set `TOMATO_TEST_DATABASE_URL` and `TOMATO_TEST_REDIS_URL` to test against real servers, as CI does.

The black-box evaluator uses only the public address and the evaluator hooks, as an outside evaluator would. It needs no admin session. If an admin token is available it also checks traces:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evaluate.ps1 -Hooks on
```

## Speed

Measured with `scripts\load.ps1`. **The model provider was a synthetic local process, not OpenAI or Gemini.** Everything else was real and switched on: key check, rate limit, redaction, blocked topics, routing, budget hold and settlement, and traces. The answer cache was off, so every request reached the provider. Each request was checked to be complete, redacted, billed and traced.

The target is a gateway overhead under 50 ms at the 95th percentile, with 50 streams open at once.

- **First event overhead:** from a request entering the gateway to its first event leaving, minus the time that same request waited at the provider for its first event.
- **Whole stream overhead:** from entering the gateway to the end of the response, minus every interval the provider spent waiting for this request, with overlaps counted once.

Both are worked out for each request before any percentile is taken. The provider waits 300 ms before the first of 40 events, then 25 ms between events.

Final runs, 22 December 2026, after a restart and with every change in Phase 11. The CPU check was 44 to 57 ms:

| Setup | Arrival | First event overhead, p95 of each trial | Whole stream overhead, p95 of each trial | Requests measured | Errors | Target |
|---|---|---|---|---|---|---|
| 1 gateway | Rolling | 329.1, 54.4, 42.4 ms | 334.5, 71.7, 53.5 ms | 894 | 0 | Missed |
| 1 gateway | Burst | 169.2, 210.3, 211.0 ms | 282.2, 216.4, 213.7 ms | 600 | 0 | Missed |
| 4 gateways | Rolling | 31.4, 29.1, 32.0 ms | 50.2, 36.9, 49.1 ms | 854 | 0 | Met |
| 4 gateways | Burst | 85.9, 94.2, 82.8 ms | 92.6, 101.0, 107.4 ms | 600 | 0 | Missed |

The medians were 21 to 73 ms with one gateway and 13 to 14 ms with four, for rolling streams. With more streams, rolling, one trial each:

| Setup | Streams | First event overhead p95 | Requests measured | Refused with 503 | Gateway CPU |
|---|---|---|---|---|---|
| 1 gateway | 100 | 360.0 ms | 565 | 0 | 0.82 cores |
| 1 gateway | 200 | 2,155.8, 1,904.5, 2,043.4 ms in three runs | 346, 487, 493 | 86, 7, 8 | 0.84 to 0.88 cores |
| 4 gateways | 200 | 221.8 ms | 1,345 | 0 | 2.55 cores in all |

*Rolling* means 50 clients that each start a new stream when the last one ends, spread out so that 50 are open. *Burst* means 50 clients that start at the same instant, four times. Between 44 and 50 streams were open at every moment of a rolling trial with 50 clients, and all 50 at once in every burst.

**What this shows.** With 50 open streams, four gateway processes meet the target. One gateway process uses one CPU core, and on this laptop it meets the target in some trials and not others: in the run above, two trials came in at 42 and 54 ms and one at 329 ms. On 21 December, before the per-team connection share and the two connection changes, one gateway measured 36 to 42 ms in all three trials. Fifty requests arriving in the same millisecond queue for that core, so a burst misses the target even with four gateways. At 200 streams one gateway is overloaded: some budget checks time out and those requests get a 503.

Machine: Intel Core Ultra 5 225H (14 logical CPUs) on mains power, Windows 11, Python 3.12.10, embedded PostgreSQL 16.15, and the in-memory **fake** Redis. The "CPU check" is a fixed piece of Python work timed before and after each run. Laptops change speed with power and heat, so only runs with similar checks are comparable. CI repeats the measurement on Linux with real Redis and PostgreSQL. A shared CI runner is too noisy to fail a build on speed, so those numbers are only reported there.

To repeat it. This uses its own ports and a temporary database, and takes about two minutes:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\load.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\load.ps1 -Gateways 4
```

To break one thing at a time under load, a slow provider, a provider that answers 429, no trace worker and a locked budget row:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\drills.ps1
```

[Architecture](docs/architecture.md#speed-and-outages) has the bottleneck and the drills' results.

## Configuration

[.env.example](.env.example) lists every setting. Invalid combinations stop a process at startup, for example real mode without both provider keys.

## Use real providers

This costs money. Each team can spend up to its monthly budget, INR 500 by default, and evaluator teams share INR 1,000. Budgets rely on the prices in the catalogue, so also set a spending limit with each provider. Create `.env` with `scripts\init-env.ps1`, set `TOMATO_PROVIDER_MODE=real`, and add both keys. Restart, then run each provider's check. Each sends about 12 small requests.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1 -Live -Provider openai
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1 -Live -Provider gemini
```

To compare the example prompts on real models, first see the highest possible cost. This sends nothing to a provider:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evals.ps1 -Live
```

Then run it with a limit in rupees that you choose. This costs money:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evals.ps1 -Live -BudgetInr 25
```

The refund agent can also run on real models. Its four conversations make about 15 calls, and its team can spend at most INR 200 a month. This costs money:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\refunds.ps1 -Live
```

To test one provider, set `TOMATO_REFUND_MODEL` in `.env` to one of its models and restart.

## Create a team and key

```powershell
$admin = @{ Authorization = "Bearer $(Get-Content .local\admin-token)" }
```

```powershell
$team = Invoke-RestMethod http://127.0.0.1:8080/api/admin/teams -Method Post -Headers $admin -ContentType application/json -Body '{"name":"Support","config":{"rpm":30}}'
```

```powershell
$key = Invoke-RestMethod "http://127.0.0.1:8080/api/admin/teams/$($team.id)/keys" -Method Post -Headers $admin
```

```powershell
Invoke-RestMethod http://127.0.0.1:8080/v1/tomato/probe -Headers @{ Authorization = "Bearer $($key.api_key)" }
```

```powershell
Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions -Method Post -Headers @{ Authorization = "Bearer $($key.api_key)" } -ContentType application/json -Body '{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}]}'
```

The [admin API reference](docs/architecture.md#admin-api) lists every route.

## Documents

- [Architecture and decisions](docs/architecture.md)
- [Progress and evidence](docs/progress.md)
- [Build specification](TOMATO_BUILD.md)
