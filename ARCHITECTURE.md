# Architecture

A one-page overview. The full version, with every decision and its cost, is in [docs/architecture.md](docs/architecture.md).

## Request path

```mermaid
flowchart LR
  client([API client or browser]) --> origin[One public origin]
  origin -->|/v1/*| gateway[Gateway]
  origin -->|/api/admin, /api/eval, /api/client, /api/health| control[Control API]
  origin -->|/api/refunds/*| refund[Refund agent]
  origin -->|everything else| web[Next.js pages]
  gateway --> providers{{Groq and Gemini}}
  gateway --> pg[(PostgreSQL + pgvector)]
  gateway --> redis[(Redis)]
  control --> pg
  refund -->|/v1, like any client| gateway
  gateway -.->|Redis Stream| trace[Trace worker]
  trace -.-> pg
  control -.->|queued runs| evals[Eval worker]
  evals -.->|like any client| gateway
```

Solid lines are part of a request. Dotted lines are background work that a reply never waits for.

## What happens to a chat request

1. **Key and limits.** The gateway finds the team from its key and checks its requests per minute.
2. **Guardrails.** Personal details are replaced with placeholders before anything else reads the text. Blocked topics are refused.
3. **Cache.** A close enough earlier question from the same team is answered from pgvector, if the team allows it.
4. **Route.** The team's policy orders the models. A breaker skips a provider that keeps failing.
5. **Budget.** The worst-case cost is held in PostgreSQL before the call, then settled once from the reported usage.
6. **Provider.** On an error the next model is tried, under a new hold.
7. **Trace.** Timings, tokens and cost go to Redis, and a worker stores them. No message text is kept in a trace.

## Services

| Service | Job | Code |
|---|---|---|
| Gateway | Everything above | `python-tomato/apps/gateway` |
| Control API | Teams, keys, prompts, evals, reports, sign-in | `python-tomato/apps/control` |
| Refund agent | A support agent with tools, built on the gateway | `python-tomato/apps/refund_agent` |
| Trace worker | Stores traces, sends spend alerts | `python-tomato/apps/trace_worker` |
| Eval worker | Runs prompt and model comparisons | `python-tomato/apps/eval_worker` |
| Web | Operations console, `/client`, `/shop`, `/status` | `web-tomato` |

Services never import each other; a test enforces it. Shared contracts are in `python-tomato/shared`.

## Main decisions

| Decision | Why | Cost |
|---|---|---|
| Hold the cost first, settle once, in an append-only ledger | Parallel requests cannot overspend a budget | A call with unknown usage is charged its full hold |
| Budgets fail closed, rate limits fall back to local counting | Money needs certainty, a rate limit only needs to be close | A database outage stops chat |
| The refund agent's model only suggests | Ownership, policy and amounts are decided in code, and only the customer's confirmation issues a refund | One more click |
| Exact vector search, then word rules | No similarity threshold separates "enable" from "disable" | Some real paraphrases miss the cache, and it knows only English |
| Provider keys go only to the gateway | No other service can call a provider | None |

## On Vercel

[vercel.json](vercel.json) runs the pages, gateway, control API and refund agent as services in one project, with PostgreSQL on Neon and Redis on Upstash. The two workers are a daemon that is normally off, so traces wait in Redis and `/status` shows the workers as down. Details: [docs/deployment.md](docs/deployment.md#everything-on-vercel-demo).
