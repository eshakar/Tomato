# Tomato AI Platform

Full specification: [TOMATO_BUILD.md](TOMATO_BUILD.md). Progress and evidence: [docs/progress.md](docs/progress.md). Decisions: [docs/architecture.md](docs/architecture.md).

Work on one phase at a time. Read those three files and `git status` first, run that phase's acceptance checks plus relevant regressions, update `docs/progress.md` with evidence, then stop.

## Rules that always apply

- Keep the external contract in TOMATO_BUILD.md exact: `/v1/chat/completions`, `/api/eval/team`, `/api/eval/providers`, the `X-Tomato-Chaos` header and `TOMATO_EVAL_ENABLED`.
- Never print credentials or put them in prompts, logs, fixtures, screenshots, Git or browser bundles.
- No deployment, publishing or paid provider calls without the user's explicit authorization.
- Fixture adapters are labelled as fixtures. Real mode never falls back to them.
- Never invent test counts, prices, metrics or provider responses. Record unrun checks as pending.
- Remove an entry from `shared/capabilities.py` only when its phase passes its acceptance checks.
- Each phase report lists changed files, exact PowerShell commands, passed/failed/skipped checks, risks and a suggested commit message.

## Layout

- `python-tomato/apps/<service>`: one process each. Services never import each other; `tests/test_boundaries.py` enforces it.
- `python-tomato/shared`: contracts and libraries. `python-tomato/devtools`: local tooling, never shipped in the image.
- `infra/Caddyfile` is the public proxy. `devtools/dev_proxy.py` mirrors it for native runs; a test keeps the routes equal.
- Database changes that affect a key or team must notify the `tomato_config` channel, or gateways serve stale settings.
- Migrations must stay compatible with the previous release, because readiness accepts a newer schema.

- Nothing may read chat text before `apps/gateway/guardrails.py` has redacted it. New stores, logs and calls take a `SafeChatRequest`.
- Every provider call goes through `apps/gateway/metering.py`: hold first, then settle exactly once. `usage_ledger` is append-only.
- Ledger steps are the PostgreSQL functions `tomato_reserve` and `tomato_move`: change them only in a new migration. Each call waits for its team's share of connections (a lane), so one locked row cannot stop other teams.
- Speed claims come from `scripts\load.ps1` runs, labelled synthetic, with the CPU check. Never compare runs whose CPU checks differ widely.
- After changing `apps/gateway/questions.py`, raise `RULES_VERSION` in `cache.py` and repeat the measurements in docs/architecture.md.
- `apps/gateway/prompts.py` is the one step before redaction. It only joins text, and must not log or store any.
- Eval cases go through the gateway with `strict_model`, on the run's own temporary team. Never count a fallback or cached answer, and keep fixture and real results labelled.
- Prompt versions and dataset versions are immutable. A change is a new version.
- Traces hold no message, model output, unknown model name or key. A new field goes into `shared/traces.py`, `shared/models.py` and a migration. Spending figures come from the ledger, never from traces.
- The refund agent's model only suggests. Ownership, policy, amounts and confirmation are decided in `shared/refunds.py` and `apps/refund_agent/store.py`, never by a prompt. A refund is issued only by the customer's confirm request.
- The refund agent reaches models only through the gateway. It never gets a provider key.
- After changing a control or refund route or response, run `scripts\api-types.ps1`.
- The console never stores a credential in the browser. Its session is an HttpOnly cookie, and changes need the `X-Tomato-Console` header. The customer page (`/shop`) follows the same rule: its sign-in is the `tomato_customer` HttpOnly cookie on `/api/refunds`, and changes need `X-Tomato-Shop`. The client dashboard (`/client`) too: a team signs in with an API key that is never kept, gets the `tomato_client` HttpOnly cookie on `/api/client`, sees and manages only its own team, and changes need `X-Tomato-Client`. A client may lower its limits but never raise one above `team_limits`, the administrator's values; only an admin change updates those.
- One animation library per element: Framer Motion for drawers, figures and sliding markers, GSAP for the route replay and the growing tomatoes, React Three Fiber for the tomatoes and the provider picture. 3D code loads after the figures, never before them. Colours come from the variables in `web-tomato/app/globals.scss`, day and night.
- After changing `shared/redaction.py`, run `scripts\redaction.ps1`. Tune patterns on `devtools/redaction_cases/dev.jsonl` only; the held-out set measures them.
- `apps/metrics_mcp` reads aggregates only, with the metrics reader token, and refuses to start with any credential that can change things. Never give it a tool that takes SQL or returns a prompt, reply or request ID.
- An experiment's variants are prompt versions, fixed at its start. Assignment lives in `shared/experiments.py` only. Never store or log `tomato.session`, never return an experiment's salt, and keep the variant in the cache scope.
- Shadow traffic is offered only after the production answer is complete, with `put_nowait` on the bounded queue in `apps/gateway/shadow.py`, and is billed to the team's `shadow` team. It never streams, never sends tools, never changes a breaker and never stores text.
- Spend alerts are found and sent by the trace worker (`apps/trace_worker/alerts.py`), from ledger figures only. Each threshold fires once a month per team (a unique index, not a lock). Webhook addresses go through `shared/webhooks.py`: public addresses only, pinned after the check, no redirects, and a payload with no text, key or request ID. A signing secret is shown once and never logged.
- `python-tomato/shared/catalog.json` is the only place model names and abilities live. Check official docs before changing it.

## Commands (PowerShell, repo root)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
powershell -ExecutionPolicy Bypass -File scripts\check.ps1
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
powershell -ExecutionPolicy Bypass -File scripts\contract.ps1 -Hooks on
powershell -ExecutionPolicy Bypass -File scripts\sdk.ps1
powershell -ExecutionPolicy Bypass -File scripts\evals.ps1
powershell -ExecutionPolicy Bypass -File scripts\refunds.ps1
powershell -ExecutionPolicy Bypass -File scripts\api-types.ps1
powershell -ExecutionPolicy Bypass -File scripts\e2e.ps1
powershell -ExecutionPolicy Bypass -File scripts\evaluate.ps1 -Hooks on
powershell -ExecutionPolicy Bypass -File scripts\load.ps1
powershell -ExecutionPolicy Bypass -File scripts\drills.ps1
powershell -ExecutionPolicy Bypass -File scripts\redaction.ps1
powershell -ExecutionPolicy Bypass -File scripts\mcp-demo.ps1
powershell -ExecutionPolicy Bypass -File scripts\ab-demo.ps1
powershell -ExecutionPolicy Bypass -File scripts\shadow-demo.ps1
```

## Version constraints

- Sass stays on 1.x: Next.js 16.5 does not accept 2.x.
- TypeScript stays below 6.1: required by `eslint-config-next` 16.5.
- ESLint stays on 9.x: the React, import and jsx-a11y plugins do not support 10.
- React must stay below 19.4 for React Three Fiber 9.
