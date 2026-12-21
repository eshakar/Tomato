# Architecture

## Request path and background workers

Solid lines are synchronous. Dotted lines are background work that a response never waits for. Phase numbers mark links that do not exist yet.

```mermaid
flowchart LR
  client([API client or browser]) --> proxy[Caddy: single public origin]

  subgraph hot[Request path]
    proxy -->|/v1/*| gateway[Gateway]
    gateway --> pg[(PostgreSQL + pgvector)]
    gateway --> redis[(Redis)]
    gateway -->|Phase 02| providers{{OpenAI and Gemini}}
  end

  proxy -->|/api/eval, /api/admin, /api/health| control[Control API]
  proxy -->|/api/refunds/*| refund[Refund app]
  proxy -->|everything else| web[Next.js UI]
  control --> pg
  control --> redis
  refund -->|Phase 09| gateway

  subgraph background[Background workers]
    trace[Trace consumer]
    evals[Eval worker]
  end
  gateway -.->|Phase 07: Redis Streams| trace
  trace -.-> pg
  evals -.->|Phase 08| gateway
```

## Startup order

1. PostgreSQL and Redis become healthy.
2. The one-shot `migrate` job applies Alembic migrations under an advisory lock and exits.
3. The five Python processes start. Each is ready only when both stores answer and the schema is current.
4. The proxy opens once the gateway, control API, refund app and UI are healthy.

## Health

| Endpoint | Answers | Used by |
|---|---|---|
| `/healthz` on each process | The process is alive. Touches no dependency. | Liveness |
| `/readyz` on each process | It can do work now: stores reachable, schema applied. | Container health checks |
| `/api/health` on the public origin | All processes and stores, plus features not built yet. 200 or 503. | Status page, smoke tests |

Each process writes its readiness to an expiring Redis key every 5 seconds. The control API reads those keys, so a crashed process shows as down within 15 seconds. With replicas, the key means "at least one instance".

`/api/health` is public and deliberately coarse. It exposes states, never hosts, versions or error text.

## Teams, keys and live settings

- A key is `tmt_` plus 256 random bits. The database holds its SHA-256 hash and a 12-character prefix. The full key appears once, in the response that creates it.
- A key stops working at its `revoked_at` or its team's `expires_at`, whichever is earlier, or while its team is inactive. Rotation can leave the old key working for up to 24 hours.
- Every change to a team raises `config_version`, writes an audit row in the same transaction, and fires a PostgreSQL notification on commit. The audit table refuses updates and deletes.
- The gateway reads teams straight from PostgreSQL, never through the control API, and caches up to 10,000 keys. A notification clears a team's entries.
- The cache is used only while the notification connection is up. Without it, every lookup reads the database. Entries also last at most 10 seconds, in case that connection dies without anyone noticing.
- Unknown keys are not cached, so a new key works at once.

### Admin API

All under `/api/admin`, with `Authorization: Bearer <TOMATO_ADMIN_TOKEN>`.

| Method and path | Purpose |
|---|---|
| `POST /teams`, `GET /teams?kind=&limit=&offset=` | Create and list teams |
| `GET /teams/{id}`, `PATCH /teams/{id}` | Read or change a team. `expected_version` guards against overwriting someone else's edit. |
| `GET /teams/{id}/keys`, `POST /teams/{id}/keys` | List prefixes, issue a key |
| `POST /teams/{id}/keys/{key_id}/rotate` | Replace a key, with optional `overlap_seconds` |
| `DELETE /teams/{id}/keys/{key_id}` | Revoke a key |
| `GET /audit?team_id=&before_id=&limit=` | Read the audit trail |

`GET /v1/tomato/probe` shows a team key its own team and settings. It uses the same key check that chat completions will use.

### Evaluator hooks

`POST /api/eval/team` and `GET /api/eval/providers` exist only when `TOMATO_EVAL_ENABLED=true`. They need no credentials, so three things bound abuse: teams expire after 24 hours (`TOMATO_EVAL_TEAM_TTL_HOURS`), one deployment creates at most 1,000 an hour (`TOMATO_EVAL_MAX_TEAMS_PER_HOUR`), and production refuses to start with the flag on. A caller may still request any budget. Phase 05 must add one spending cap across all evaluator teams.

### Defaults for a new team

60 requests a minute, 2,000,000 tokens and 500 INR a month, cheapest route, every model, cache on for 1 hour at 0.95 similarity, no blocked topics. Limits are stored and shown but not enforced until Phases 03 to 06.

## Decisions

| Decision | Reason | Cost |
|---|---|---|
| One Python project and one image, five entrypoints | One lockfile and no version skew between services | Every image carries all dependencies |
| `/api/health` sits outside `/api/admin/*` | The status page and smoke tests need it without a session | One extra public route |
| Workers serve HTTP health probes on the internal network | All five processes are probed the same way | An unused port per worker |
| Caddy as the public proxy | Per-route flushing for SSE, and simple TLS in Phase 12 | None noted yet |
| Provider keys are passed only to the gateway | The refund app and workers cannot call a provider directly | None |
| Fixture mode is refused in evaluator and production | A deployment can never serve fake answers | Deploying needs both keys |
| Evaluator hooks are refused in production | Hooks create keys without an admin session | A separate evaluator deployment |
| PostgreSQL notifications for cache clearing, not Redis | Sent only if the change commits, so there is no second write to lose | One extra connection per gateway; needs session pooling if a pooler is added |
| Plain SHA-256 for keys | Keys are random, so slow hashing adds cost and no safety | None |
| One admin token | Enough until Phase 10 adds sessions | The audit trail cannot tell admins apart |
| One route policy per team, stored on the team | The contract says "the team's current route policy" | A second named route would need a new table |
| Readiness accepts a schema newer than the build | Old instances stay up during a rolling deploy | Migrations must be backward compatible |
| Native mode uses embedded PostgreSQL and fakeredis | The build machine has no Docker | Real Redis is only exercised in CI and Compose |

## Limitations today

- `allowed_models` accepts any name until the model catalogue arrives in Phase 02.
- Expired evaluator teams stop working but their rows stay. Phase 12 should document cleanup.
- `X-Tomato-Service` response headers reveal which process answered. Smoke tests use this to prove routing.
- Compose uses one PostgreSQL superuser for everything. Phase 12 should split migration and application roles.
- Image tags are pinned by version, not by digest.
