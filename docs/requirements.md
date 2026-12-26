# Requirement map

[TOMATO_BUILD.md](../TOMATO_BUILD.md) has no scoring table, so this maps its own rows instead: the contract and each phase. Paths are under `python-tomato/` unless they start with `web-tomato/`, `infra/` or `scripts/`. Evidence refers to [progress.md](progress.md) by phase.

Status: **done** means built and passing its offline checks. **Partly** means a stated part is missing. **Pending** means it needs something external, usually a live provider call or a deployment, which have not happened.

## Contract

| Requirement | Source | Tests | Evidence | Status |
|---|---|---|---|---|
| `POST /v1/chat/completions`, OpenAI format, plain and streamed, OpenAI SDK without custom headers | `apps/gateway/app.py`, `completions.py` | `test_chat.py`; `devtools/sdk_check.py` with the official SDK | Phase 02, 11 (`sdk.ps1` 22 of 22, `evaluate.ps1`) | Done offline. Live pending |
| `X-Tomato-Chaos: fail-provider=<name>`, only when hooks are on | `apps/gateway/routing.py` (`parse_chaos`) | `test_routing.py`, `test_chat.py` | Phase 03, 11 | Done |
| Cache hits and retries cannot hide chaos | `apps/gateway/cache.py` (`ineligible`), `routing.py` | `test_cache.py::test_chaos_is_never_hidden_by_a_hit`, `test_routing.py` | Phase 06, 11 | Done |
| Unknown models and `auto` use the team's route policy | `apps/gateway/routing.py` | `test_routing.py` | Phase 03, 11 | Done |
| `POST /api/eval/team`: any subset, one team and one key, 200 `{"api_key"}`, zero budget honoured, nonzero defaults | `apps/control/evaluator.py` | `test_teams.py`, `test_metering.py`; `devtools/evaluator.py` | Phase 01, 11 (`evaluate.ps1` 73 of 73) | Done |
| `GET /api/eval/providers` lists the names chaos accepts | `apps/control/evaluator.py` | `test_teams.py` | Phase 01, 11 | Done, with a difference: it returns `["groq","gemini"]`, not the spec's example `["openai","gemini"]`, since Groq replaced OpenAI at the user's choice. The spec asks for the configured names |
| `TOMATO_EVAL_ENABLED`: off means 404 and no chaos; usable without an admin session | `shared/config.py`, `apps/control/app.py` | `test_teams.py`, `test_chat.py`, `test_config.py` | Phase 11 (`evaluate.ps1 -Hooks off` 6 of 6) | Done |

## Phases

| Phase | Requirement | Source | Tests | Evidence | Status |
|---|---|---|---|---|---|
| 00 | Separate processes, one origin, proxy routes, SSE unbuffered, health and readiness, startup order, CI | `apps/*/__main__.py`, `infra/compose.yaml`, `infra/routes.caddy`, `.github/workflows/ci.yml` | `test_boundaries.py`, `test_proxy_routes.py`, `test_compose.py`, `test_health.py` | Phase 00, CI | Done |
| 01 | Teams, hashed keys, rotation and revocation, admin auth, audit, cached configuration with invalidation | `apps/control/teams.py`, `admin.py`, `shared/keys.py`, `apps/gateway/directory.py` | `test_teams.py` | Phase 01 | Done |
| 02 | Provider adapters (Groq, which replaced OpenAI on 22 December, and Gemini), streaming, tools, labelled fixtures, real mode never uses fixtures | `apps/gateway/providers/` | `test_providers.py`, `test_chat.py`, `test_config.py` | Phase 02 | Done offline. Live pending |
| 03 | Cheapest, fastest, best quality; fallback; shared breaker with probe lease | `apps/gateway/routing.py`, `dispatch.py`, `health.py` | `test_routing.py`, `scripts/drills.ps1` | Phase 03, 11; CI drills | Done offline. Live pending |
| 04 | Redaction before anything reads text, blocked topics, JSON schema checks and repair | `apps/gateway/guardrails.py`, `topics.py`, `structured.py` | `test_guardrails.py` | Phase 04 | Done offline. Live pending |
| 05 | RPM, token caps, INR budgets, hold then settle once, append-only ledger | `apps/gateway/ratelimit.py`, `metering.py`, `shared/billing.py`, migration 0009 | `test_ratelimit.py`, `test_metering.py`, `test_billing.py`, `test_db_roles.py` | Phase 05, 11 | Done offline. Live pending |
| 06 | Semantic cache with isolation and false-hit protection | `apps/gateway/cache.py`, `questions.py`, `encoder.py` | `test_cache.py`, `test_questions.py`, `tests/data/cache_pairs.json` | Phase 06; [architecture](architecture.md#measurements) | Done. English only |
| 07 | Traces without content, list and detail, figures, spend from the ledger | `apps/gateway/traces.py`, `apps/trace_worker/`, `apps/control/reports.py`, `shared/traces.py` | `test_traces.py`, `test_reports.py` | Phase 07, 11 | Done. Summary tables needed above about 100,000 traces a day |
| 08 | Immutable prompt versions, promotion and rollback, queued evals: 2 prompts × 2 models × all cases | `apps/control/prompts.py`, `evals.py`, `apps/eval_worker/` | `test_prompts.py`, `test_evals.py` | Phase 08 | Done with fixtures. **The live comparison is pending**, so there is no real eval matrix yet |
| 09 | Refund agent: model suggests, policy decides, confirmation issues one refund, gateway only | `apps/refund_agent/`, `shared/refunds.py` | `test_refunds.py`, `test_refund_policy.py`, `scripts/refunds.ps1` | Phase 09 | Done offline. Live pending |
| 10 | Console with HttpOnly session, no stored credential, accessible charts | `web-tomato/app/`, `web-tomato/components/`, `apps/control/sessions.py` | `test_sessions.py`, `web-tomato/e2e/*.spec.ts` | Phase 10, CI | Done |
| 11 | Black-box evaluator, load test, outage drills, contract audit | `devtools/evaluator.py`, `load_test.py`, `outage_drills.py` | `test_load.py`, `scripts/evaluate.ps1`, `scripts/load.ps1`, `scripts/drills.ps1` | Phase 11, CI | Done. Target met with 4 gateways, not with 1 or in bursts |
| 12 | TLS, SSE-friendly proxy, private Redis and PostgreSQL | `infra/Caddyfile.deploy`, `infra/compose.deploy.yaml`, `infra/routes.caddy` | `test_proxy_routes.py`, `test_compose.py`, CI `caddy validate` | Phase 12 | Built. The Vercel demo is live; the two-server setup is **not deployed** |
| 12 | Migration and rollback commands, separate database roles | `shared/migrate.py`, `shared/db_roles.py`, `scripts/deploy.ps1` | `test_migrate.py`, `test_db_roles.py` | Phase 12 | Done |
| 12 | Secret injection, health checks, admin authentication | `shared/config.py` (`*_FILE`), `infra/compose.yaml` secrets, `apps/control/sessions.py` | `test_config.py`, `test_compose.py`, `test_sessions.py` | Phase 12 | Done |
| 12 | Normal and evaluator configurations, hooks on the evaluator only | `infra/deploy/*.env.example`, `scripts/deploy.ps1` (`check`) | `test_compose.py::test_only_the_evaluator_deployment_has_the_hooks`, `test_config.py` | Phase 12 | Done |
| 12 | Bounded and monitored test-key spend, documented cleanup | `shared/billing.py` (evaluator pool), `apps/control/reports.py` (`/metrics/budgets`), `apps/control/cleanup.py` | `test_cleanup.py`, `test_metering.py` | Phase 12; [deployment](deployment.md#spending) | Done. Provider-side limits are yours to set |
| 12 | Public smoke script, workflow without secrets for forks | `devtools/public_check.py`, `scripts/public-smoke.ps1`, `.github/workflows/deploy-check.yml` | `test_workflows.py` | Phase 12 | Done locally. **Never run against a public URL** |
| 12 | Scan files and history for sensitive material | `devtools/secret_scan.py`, CI `secrets` job | `test_secret_scan.py` | Phase 12 | Done |
| 12 | New public repository created after the unlock | | | GitHub: created 2026-12-21 05:31:38 UTC | **Unknown**: the unlock time is not recorded |
| 12 | README, demo, walkthrough answers | `README.md`, [demo](demo.md), [walkthrough](walkthrough.md) | `scripts/demo.ps1` run end to end in fixture mode | Phase 12 | Done |
| 12 | Rerun the public contract suite after deployment | | | | **Pending** on the Vercel demo |
