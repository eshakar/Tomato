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
| Readiness accepts a schema newer than the build | Old instances stay up during a rolling deploy | Migrations must be backward compatible |
| Native mode uses embedded PostgreSQL and fakeredis | The build machine has no Docker | Real Redis is only exercised in CI and Compose |

## Limitations today

- `X-Tomato-Service` response headers reveal which process answered. Smoke tests use this to prove routing.
- Compose uses one PostgreSQL superuser for everything. Phase 12 should split migration and application roles.
- Image tags are pinned by version, not by digest.
