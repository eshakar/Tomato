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
