# Tomato AI Platform

An OpenAI-compatible gateway with routing and fallback, guardrails, a semantic cache, rupee budgets, traces, prompt versions and evals, plus a refund agent built on top of it.

**Live: https://tomato-alpha-indol.vercel.app** ([try it](#try-the-live-site)). Architecture on one page: [ARCHITECTURE.md](ARCHITECTURE.md).

**Status: Phases 00 to 12 built and running on Vercel with real Groq and Gemini models.** CI uses labelled fixture providers and a synthetic load provider. Evidence for every phase, including the live runs, is in [docs/progress.md](docs/progress.md), and [docs/requirements.md](docs/requirements.md) maps each requirement to its code and tests.

## Try the live site

No sign-in needed. This makes a team that lasts 24 hours and asks one question:

```powershell
$site = 'https://tomato-alpha-indol.vercel.app'
$key = (Invoke-RestMethod "$site/api/eval/team" -Method Post -ContentType application/json -Body '{"rpm":10,"budget_inr":5}').api_key
$reply = Invoke-RestMethod "$site/v1/chat/completions" -Method Post -Headers @{ Authorization = "Bearer $key" } -ContentType application/json -Body '{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}]}'
$reply.choices[0].message.content
```

The console, `/client` and `/shop` need an account: teams made this way cannot sign in there. After a quiet spell the first request takes several seconds. All teams made this way share INR 200 a month.

## Screenshots

The pages that need an account: four from the operations console, then the client dashboard and the customer page. Taken on a local copy with a made-up team and customer: the replies, times and amounts come from labelled test fixtures, not real models.

**One request, explained.** Groq was made to fail, Gemini answered, and the ledger shows what was held and charged.

![A request's details: Groq failed in a chaos test, Gemini answered as the fallback, with each attempt, the ledger entries and how the route was chosen](docs/images/console-trace.png)

**Overview.** Response times, spending, provider health and the budget left. The tomato ripens as a team spends its budget.

![The overview page: response times, who spends the most, provider health, and the budget left for one team](docs/images/console-overview.png)

**Providers.** Each model's state, and the latest requests that were rerouted.

![The providers page: the state, calls and response times of each Groq and Gemini model, and four rerouted requests](docs/images/console-providers.png)

**Prompts.** Versions never change once saved. Compare two, then promote one.

![The prompts page: editing a refund prompt, its two versions with version 1 live, and the difference between them](docs/images/console-prompts.png)

**Client dashboard, `/client`.** A team signs in with its API key and sees only its own budget and requests. The start of the key is covered here.

![The client dashboard: the budget left this month, a green tomato, and the team's requests, response times and spending by day](docs/images/client-dashboard.png)

**Customer page, `/shop`.** The assistant can suggest a refund. The shop's rules decide, and only the customer's click issues it.

![The customer page: made-up orders on the left, and a chat about a damaged kettle with a refund offer waiting for the customer to confirm](docs/images/shop-refund.png)

## Architecture

```
            HTTPS (Caddy: TLS, HSTS, unbuffered SSE)
                          │
     /v1/*         /api/admin/* /api/eval/*     /api/refunds/*        /*
       │                 │                            │                │
   gateway ─────┐     control                    refund-agent ──► gateway   web (Next.js)
   (hot path)   │     (teams, keys, prompts,      (tools, policy,
       │        │      evals, reports)              confirmations)
       │        └─► Redis stream ─► trace-worker ─► PostgreSQL
       ├─► Groq, Gemini             eval-worker ──► gateway
       └─► PostgreSQL (ledger functions, cache vectors), Redis (rate limits, breakers)
```

| Service | Owns | Entry point |
|---|---|---|
| `gateway` | `/v1/*`: key check, rate limit, redaction, topics, routing, breakers, cache, budget hold and settlement, provider calls, trace hand-off | `python-tomato/apps/gateway` |
| `control` | `/api/admin/*`, `/api/eval/*`, `/api/client/*`, `/api/health`: teams, keys, prompts, datasets, evals, reports, console sessions, the client dashboard | `python-tomato/apps/control` |
| `trace-worker` | Stores traces from the Redis stream | `python-tomato/apps/trace_worker` |
| `eval-worker` | Runs queued evals through the gateway, each on a temporary team | `python-tomato/apps/eval_worker` |
| `refund-agent` | `/api/refunds/*`: conversations, confirmations and the customer page's sign-in. Reaches models only through the gateway | `python-tomato/apps/refund_agent` |
| `web` | The operations console, the client dashboard at `/client`, and the customer page at `/shop` | `web-tomato` |

Services never import each other (`tests/test_boundaries.py`); shared contracts are in `python-tomato/shared`. Details and decisions: [docs/architecture.md](docs/architecture.md).

## Quickstart on Windows

You need Python 3.12 and Node.js 24. From the repository root, install pinned tools and dependencies, and build the UI:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

Start everything with the evaluator hooks on, then open http://127.0.0.1:8080:

```powershell
$env:TOMATO_EVAL_ENABLED = 'true'
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

This uses a real embedded PostgreSQL with pgvector, an in-memory **fake** Redis and a stand-in for Caddy, on ports 8101 to 8107. Sign in to the console with the admin token in `.local\admin-token`:

```powershell
Get-Content .local\admin-token | Set-Clipboard
```

With Docker, Compose runs the same services behind the real Caddy. `init-env.ps1` creates `.env` with random secrets, or adds the ones an older `.env` lacks, and `compose.ps1` turns them into the secret files the containers read:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\init-env.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 up --build --wait
```

To deploy with TLS, see [docs/deployment.md](docs/deployment.md).

## Environment variables

[.env.example](.env.example) lists every setting. Invalid combinations stop a process at startup.

| Variable | Meaning |
|---|---|
| `TOMATO_ENV` | `local`, `evaluator` or `production`. Deployed environments refuse fixture mode, and production refuses the hooks |
| `TOMATO_PROVIDER_MODE` | `fixture` (labelled canned replies) or `real` (needs both provider keys) |
| `TOMATO_EVAL_ENABLED` | `true` turns on `/api/eval/*` and `X-Tomato-Chaos`. Evaluator deployment only |
| `TOMATO_EVAL_MONTHLY_BUDGET_INR` | One monthly budget shared by all evaluator teams |
| `TOMATO_ADMIN_TOKEN` | Admin bearer token, 32+ characters. Control API only |
| `TOMATO_METRICS_READER_TOKEN` | Optional. A token that can only read aggregate metrics, for the [MCP server](docs/mcp.md) |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | Provider keys. Gateway only |
| `TOMATO_DATABASE_URL`, `TOMATO_REDIS_URL` | Data stores. Services connect as `tomato_app` |
| `TOMATO_DATABASE_CONNECTIONS` | Connections per process. One team may use a third |
| `TOMATO_BILLING_TIMEZONE` | Where monthly limits reset |

Any secret can come from a file instead: set `NAME_FILE` to its path. Deployments do only this.

## Use it

Create a team and a key (PowerShell):

```powershell
$admin = @{ Authorization = "Bearer $(Get-Content .local\admin-token)" }
```

```powershell
$team = Invoke-RestMethod http://127.0.0.1:8080/api/admin/teams -Method Post -Headers $admin -ContentType application/json -Body '{"name":"Support","config":{"rpm":30,"route_strategy":"cheapest"}}'
```

```powershell
$key = Invoke-RestMethod "http://127.0.0.1:8080/api/admin/teams/$($team.id)/keys" -Method Post -Headers $admin
```

```powershell
Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions -Method Post -Headers @{ Authorization = "Bearer $($key.api_key)" } -ContentType application/json -Body '{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}]}'
```

With the official OpenAI SDK for Python, no custom header needed:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="tmt_...")
stream = client.chat.completions.create(
    model="auto",  # or any name: unknown names use the team's route policy
    messages=[{"role": "user", "content": "Name three herbs that grow indoors."}],
    stream=True,
)
for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="")
```

Response headers say what happened: `X-Tomato-Provider`, `X-Tomato-Cache`, `X-Tomato-Attempts`, `X-Tomato-Redactions`, `X-Tomato-Prompt`, `X-Tomato-Experiment` and `X-Request-Id`. A prompt can be [A/B tested](docs/experiments.md) between its versions, with outcomes reported through `POST /v1/tomato/feedback`. A team can copy a sample of its traffic to a candidate model as [shadow traffic](docs/shadow.md), on a separate budget. The [admin API](docs/architecture.md#admin-api) lists every route.

## Test hooks

Only when `TOMATO_EVAL_ENABLED=true`; otherwise both answer 404 and chaos is ignored. No admin session needed.

```powershell
$eval = Invoke-RestMethod http://127.0.0.1:8080/api/eval/team -Method Post -ContentType application/json -Body '{"rpm":10,"budget_inr":25,"blocked_topics":["gambling"]}'
```

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/eval/providers
```

```powershell
Invoke-WebRequest http://127.0.0.1:8080/v1/chat/completions -Method Post -Headers @{ Authorization = "Bearer $($eval.api_key)"; 'X-Tomato-Chaos' = 'fail-provider=groq' } -ContentType application/json -Body '{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}]}' | Select-Object -ExpandProperty Headers
```

Evaluator teams expire after 24 hours, at most 1,000 can be made an hour, and all of them share one monthly budget.

## Checks

```powershell
powershell -ExecutionPolicy Bypass -File scripts\check.ps1
```

Lockfile, format, lint, strict types and tests for Python; lint, types and build for the UI. No credentials needed. Against a running platform:

| Command | What it checks |
|---|---|
| `scripts\smoke.ps1` | Health and routing through the public address |
| `scripts\contract.ps1 -Hooks on` | Teams, keys, hooks, routing, guardrails, limits, cache, prompts, evals, refunds |
| `scripts\evaluate.ps1 -Hooks on` | The contract as an outside evaluator sees it, without an admin session |
| `scripts\sdk.ps1` | The official OpenAI SDK, plain, streamed and with tools |
| `scripts\e2e.ps1` | The console in a browser |
| `scripts\public-smoke.ps1 -BaseUrl … -Hooks on` | A deployment: TLS, certificate, HSTS, redirect, routes, hooks, one stream |
| `scripts\drills.ps1` | A slow provider, a 429 provider, no trace worker, a locked budget row |

`scripts\ab-demo.ps1` runs an [A/B experiment](docs/experiments.md) end to end against a running platform: assignment, the cache split, feedback, the report and a rollback.

`scripts\shadow-demo.ps1` runs [shadow traffic](docs/shadow.md) end to end against a running platform: production latency with copies off and on, the paired report and the shadow budget limit.

`scripts\mcp-demo.ps1` asks the read-only [MCP server](docs/mcp.md) "Which team spent the most yesterday?" against a running platform.

`scripts\redaction.ps1` measures personal-detail redaction on made-up Hindi and mixed-script examples, offline; CI runs its tests.

Use `-Hooks off` when the hooks are off. CI runs all of these on every push, plus a scan of the whole history for credentials (`python -m devtools.secret_scan`).

## Models and prices

`python-tomato/shared/catalog.json` is the only place for model names, abilities and prices, checked against the providers' pages on 21 December 2026 (Gemini) and 22 December 2026 (Groq). Rupees use USD 1 = INR 92.213 (RBI reference rate, 15 December 2026).

| Model | Provider | Input, USD per million tokens | Output | Quality score |
|---|---|---|---|---|
| `openai/gpt-oss-20b` | Groq | 0.17 | 0.36 | 55 |
| `gemini-3.5-flash-lite` | Gemini | 0.30 | 2.50 | 50 |
| `gemini-3.8-flash` | Gemini | 0.75 (1.50 from 1 January 2027) | 3.75 (7.50) | 75 |
| `openai/gpt-oss-120b` | Groq | 0.33 | 0.71 | 80 |

Groq replaced OpenAI on 22 December 2026. Its two production text models are OpenAI's open-weight gpt-oss models, hosted by Groq; the `openai/` is part of Groq's model name, and `gpt-oss-20b` and `gpt-oss-120b` also work. Groq's Llama models were shut down on 16 August 2026.

Assumptions: quality scores and cold-start times are operator settings, not measurements. Groq gives no cached-input price for gpt-oss-20b, so its 0.085 is the 50% discount its caching page states. Cached input and long-context prices are in the catalogue. A call is held at its worst-case cost before it is sent and settled from the reported usage; without usage, the full hold is charged. Prices are edited by hand, so also set a spending limit with each provider.

## Speed

From `scripts\load.ps1`. **The provider was a synthetic local process.** Everything else was real: key check, rate limit, redaction, topics, routing, budget hold and settlement, traces. Overhead is the time the gateway adds, with the provider's own waiting subtracted per request before percentiles are taken. Target: p95 under 50 ms with 50 open streams.

22 December 2026, Intel Core Ultra 5 225H, Windows 11, embedded PostgreSQL, fake Redis, CPU check 44 to 57 ms:

| Setup | Arrival | First event overhead, p95 of each trial | Whole stream overhead, p95 | Requests | Errors | Target |
|---|---|---|---|---|---|---|
| 1 gateway | Rolling | 329.1, 54.4, 42.4 ms | 334.5, 71.7, 53.5 ms | 894 | 0 | Missed |
| 1 gateway | Burst | 169.2, 210.3, 211.0 ms | 282.2, 216.4, 213.7 ms | 600 | 0 | Missed |
| 4 gateways | Rolling | 31.4, 29.1, 32.0 ms | 50.2, 36.9, 49.1 ms | 854 | 0 | Met |
| 4 gateways | Burst | 85.9, 94.2, 82.8 ms | 92.6, 101.0, 107.4 ms | 600 | 0 | Missed |

At 200 rolling streams one gateway reached a p95 of 1.9 to 2.2 s and refused some requests with 503; four gateways reached 222 ms with no errors. One gateway is one Python process on one core, so the cure is more processes. On a shared Linux CI runner (4 CPUs, CPU check 43.1 ms) one gateway measured 116 to 260 ms rolling; CI only reports these numbers. Where the time goes under load, and what fills first, is in the [walkthrough](docs/walkthrough.md#4-what-breaks-first-at-10).

```powershell
powershell -ExecutionPolicy Bypass -File scripts\load.ps1 -Gateways 4
```

## Eval matrix

The comparison is 2 prompt versions × 2 models × 24 labelled cases (96 calls), through the gateway with `strict_model`, on a temporary team, with the cache off. Fallbacks and cached answers never count.

| | `openai/gpt-oss-20b` | `gemini-3.5-flash-lite` |
|---|---|---|
| `refund-classifier` version 1 | 62.5% (coverage 70.8%) | 83.3% (coverage 91.7%) |
| `refund-classifier` version 2 | 50.0% (coverage 58.3%) | 95.8% (coverage 100%) |

Accuracy from one live run, which cost INR 0.56. **19 of the 96 calls failed with `all_providers_unavailable`, 17 of them on Groq, and a failed call counts as wrong.** So the Groq column shows availability during that run as much as quality. Details: [progress](docs/progress.md).

Fixture runs complete all four cells, but their answers are made up, so their scores are not results. A live run costs at most INR 14.64 at catalogue prices; it shows that figure and stops unless you give a budget:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evals.ps1 -Live -BudgetInr 25
```

## Demo

Five minutes, six commands: [docs/demo.md](docs/demo.md). Each step prints its evidence:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Step team
```

Then `-Step outage`, `policy`, `prompts`, `refund` and `spend`. The answers to the four walkthrough questions are in [docs/walkthrough.md](docs/walkthrough.md).

## Use real providers

This costs money. Each team can spend up to its monthly budget, INR 500 by default. Set `TOMATO_PROVIDER_MODE=real` and both keys in `.env`, restart, and check each provider with about 12 small requests:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1 -Live -Provider groq
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1 -Live -Provider gemini
```

`scripts\refunds.ps1 -Live` runs the refund agent's four conversations on real models, about 15 calls.

## Limitations

- **A demo deployment.** The live site uses free plans, with the background workers normally off: traces and eval runs wait, and `/status` shows two parts down. Real latency and provider quotas are not measured.
- One gateway process misses the 50 ms target under bursts; run several.
- The cache's rules and encoder know English only. A wrong hit is still possible for differences the rules do not know; answers expire after an hour by default and an admin can clear a team's cache.
- The summary and provider figures read every trace in a range: fine to about 100,000 a day, 1 to 4 s at a million.
- Prices and the exchange rate are edited by hand.
- A call with unknown usage is charged its full hold.
- The refund agent does not stream, and requests for a person are stored but nobody is notified.

More in [architecture](docs/architecture.md#limitations-today).

## Documents

- [Architecture on one page](ARCHITECTURE.md)
- [Architecture and decisions](docs/architecture.md)
- [Metrics over MCP](docs/mcp.md)
- [A/B experiments](docs/experiments.md)
- [Shadow traffic](docs/shadow.md)
- [Deployment](docs/deployment.md)
- [Five-minute demo](docs/demo.md)
- [Walkthrough answers](docs/walkthrough.md)
- [Requirement map](docs/requirements.md)
- [Progress and evidence](docs/progress.md)
- [Build specification](TOMATO_BUILD.md)
