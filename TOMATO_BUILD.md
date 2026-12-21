# Tomato AI Platform | Claude Code build prompts

Place this file at the root of a new repository. Use the kickoff once. In later sessions use the continuation prompt with the phase number you want. Every numbered section is also a standalone task when paired with the standing instructions. Phases 00–12 cover the main submission. Phase 13 is optional.

## Kickoff

```text
Read TOMATO_BUILD.md completely. Act as the lead engineer delivering this platform. Follow its standing instructions. Implement Phase 00 only, including its checks. Create CLAUDE.md with the persistent rules and a pointer to this file, and docs/progress.md with a checklist for all phases. Do the work in this repository. Stop at the phase boundary and give me the verification report.
```

## Continuation

```text
Read CLAUDE.md, TOMATO_BUILD.md and docs/progress.md. Inspect git status and the current implementation. Execute Phase NN only. Reuse working code, fix any prerequisite failures, run that phase's acceptance checks and relevant regressions, then update progress and stop. Clearly flag any external verification still needed.
```

## Standing instructions for Claude Code

- Build working software in small, reviewable changes. Inspect before editing. Preserve user changes. Keep the exact external contract below. Keep decisions and tradeoffs in docs/architecture.md. No unrelated rewrites, publishing, paid calls or deployment without authorization. Do not print credentials or place them in prompts, screenshots, logs, fixtures, Git or browser bundles.
- Use one repository. Backend folder **python-tomato/**, frontend **web-tomato/**. Use Python, FastAPI, Pydantic, async SQLAlchemy, Alembic, PostgreSQL with pgvector, Redis and Redis Streams. Use uv and pnpm with compatible pinned lockfiles. Frontend uses Next.js App Router, strict TypeScript, SCSS Modules, Framer Motion, GSAP, React Bits and React Three Fiber with Three.js. Verify current package compatibility and provider capabilities against official docs before selecting versions. Keep provider/model names and prices configurable.
- Separate deployable processes for gateway, control API, trace consumer, eval worker, refund app and Next.js UI. A single public origin must route /v1/* to the gateway and /api/eval/* to the control API. Keep regular admin endpoints under /api/admin/* and the agent under /api/refunds/*. Disable proxy buffering for SSE. Keep the control API off the synchronous gateway path. Share typed contracts and libraries, never import another service's entrypoint.
- Default to deterministic local test adapters for CI, explicitly labeled. Real mode requires two distinct working providers, initially OpenAI and Google Gemini, using their compatible endpoints or native adapters as appropriate. Never silently fall back to fixtures in real mode. Run offline checks independently of real credentials. Record any unrun live checks as pending.
- For every phase, report changed files, exact PowerShell commands from repo root, checks passed/failed/skipped, remaining risks and a suggested commit message. Update docs/progress.md with evidence. Never invent test counts, screenshots, provider responses, pricing, metrics or performance results.

### Contract to preserve

```http
POST /v1/chat/completions
Authorization: Bearer <team_api_key>
Content-Type: application/json
X-Tomato-Chaos: fail-provider=<name>

{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}],"stream":false}
```

The chaos header is optional. TOMATO_EVAL_ENABLED=true enables both hooks and the chaos behavior on the evaluator deployment. When disabled, hooks return 404 and chaos has no effect. The evaluator must be able to use these hooks without an admin session.

- POST /api/eval/team accepts an omitted body, {}, or any subset of {"rpm":10,"budget_inr":25,"blocked_topics":["gambling"]}. Create a fresh team and exactly one key. Return HTTP 200 and {"api_key":"<new secret>"}. Honor explicit zero budget. Use sensible nonzero defaults for omitted limits.
- GET /api/eval/providers returns HTTP 200 and {"providers":["openai","gemini"]} in the proposed real configuration. List actual configured names accepted by chaos. Keep both working on the evaluator deployment.
- Every unknown model, including "auto", resolves via the team's current route policy. Make cache hits and retries unable to conceal a chaos test. Keep normal OpenAI SDK usage working without custom headers.

## Phase 00 | Repository and local runtime

```text
Create python-tomato/apps/{gateway,control,trace_worker,eval_worker,refund_agent}, python-tomato/shared, migrations, tests, web-tomato, infra, scripts and docs. Set up independent entrypoints, dependency locks, Dockerfiles, Compose, a same-origin reverse proxy, health/readiness probes, graceful shutdown, environment validation, .env.example and .gitignore. Bind internal databases privately. Include a one-shot migration service, enable pgvector and define a clean startup order. Create a minimal Next.js status page connected to a real health endpoint. Add Python lint/type/test and frontend lint/type/build commands plus CI. Write a Windows PowerShell quickstart and a diagram identifying the request path and background workers.

Verify from a clean local configuration. Run Compose validation, start available services, migrate an empty database, check health through the public origin and run smoke tests. If Docker is unavailable, run native checks and document the exact outstanding Compose checks. Do not mark unimplemented features healthy.
```

## Phase 01 | Control API, teams and test hooks

```text
Implement migrations and typed endpoints for teams, hashed high-entropy bearer keys, key rotation/revocation, route policies, token and INR caps, RPM, cache settings and blocked topics. Add authenticated admin access, tenant-scoped queries and an audit trail. Return the complete key once at issuance, then display only a safe prefix. Give the gateway direct read access to versioned configuration, with bounded caching and invalidation on changes. Implement the two exact test hooks and flag behavior above. Keep evaluator-created teams isolated, give them bounded lifetimes and constrain abuse without changing the evaluator contract. Add a minimal authenticated gateway probe using the same bearer-key dependency that chat will use.

Verify no-body, empty and partial team creation, zero budget, default routes, revoked/invalid keys, cross-team isolation, disabled hooks, expected JSON keys and immediate usability of a new key. Test through the public origin.
```

## Phase 02 | OpenAI contract and two providers

```text
Implement POST /v1/chat/completions. Define a provider interface for normal and streaming completions with shared async HTTP pools, cancellation, deadlines, safe error mapping and a capability catalog. Implement OpenAI and Gemini adapters. Normalize roles, assistant tool calls, tool results, tool_choice, finish reasons, usage, IDs, timestamps and the actual model. Support known aliases and resolve unknown names through the default policy. Handle unsupported combinations explicitly. Keep request bodies and upstream error bodies out of logs. Use synthetic non-sensitive fixtures until Phase 04.

For stream=true send text/event-stream with data frames, ordered deltas, indexed fragments of tool arguments, final finish_reason and [DONE]. Capture upstream usage internally even when the client does not request stream_options.include_usage. Include the usage event for requesting clients. Close upstream connections on disconnect.

Verify with the OpenAI Python SDK pointed at the public /v1 base URL. Test both adapters for plain chat, multiple chunks, fragmented tool arguments, a two-turn tool exchange, unknown model names and cancellation. Provide an opt-in real-mode smoke script for each provider and report exactly which tests ran.
```

## Phase 03 | Routing and outage recovery

```text
Implement cheapest, fastest and best_quality per route. Filter by capabilities, context window and team allowlist first. Rank using estimated INR cost, rolling time-to-first-token with cold-start defaults, or versioned quality scores. Add deterministic tie-breaking. Prefer a known requested model when allowed, with compatible fallback. Record why each candidate was chosen or skipped.

Handle upstream 429, 5xx, connection failures and timeouts with a small retry budget, jittered exponential backoff, Retry-After where feasible and one overall deadline. Avoid nested SDK retries. Use a shared Redis circuit breaker per provider/model with configurable defaults of five transient failures in 30 seconds, 30 seconds open and one leased half-open probe. Success closes it and failure reopens it. Never count client mistakes or chaos against global health. Inject fail-provider=<name> for this request only, bypass cache, skip that provider on all attempts and show the fallback in the trace.

Wait for a valid first event before committing SSE. Fail over before emitting content. After any emitted delta, terminate on upstream failure with a documented stream error and no replay. Verify each policy, each failure class, both chaos directions, all-down 503, concurrent probes, recovery, deadlines and no duplicate text/tool calls using controlled clocks and scripted upstreams.
```

## Phase 04 | Guardrails and safe output

```text
Create a shared sanitization layer before provider dispatch, embedding, persistence and logging. Redact Indian and international phone formats, email, Aadhaar and PAN patterns across nested messages, system prompts, tool descriptions, argument values, tool results and exceptions. Preserve protocol identifiers and JSON structure. Include Devanagari digits and Hindi examples. Avoid treating order IDs as phone numbers. Disable raw request capture in proxies, SDKs and telemetry. Never record raw streamed chunks.

Normalize and enforce per-team blocked topics before cache or dispatch. Return a stable OpenAI-shaped policy error. Support response_format.type=json_schema. Validate locally against a bounded schema, disallow remote references, and on invalid model output issue exactly one sanitized repair generation. Charge both attempts. Fail clearly on a second invalid result. Buffer schema-constrained streams until validation passes, then emit valid SSE. Document the latency tradeoff. Keep normal streams incremental.

Verify with synthetic PII canaries and recording adapters. Assert raw values never reach provider payloads, logs, cache or traces. Test blocked paraphrases, benign near-matches, valid first pass, repair success, repair failure and no invalid streamed bytes. Document pattern detection limitations.
```

## Phase 05 | RPM, token budgets and rupee accounting

```text
Implement atomic per-key rolling 60-second RPM in Redis, with Retry-After and distinct 429 error codes for RPM, token cap and INR cap. Count incoming authenticated requests once, including cache hits. Track per-team monthly limits with explicit timezone and reset rules. Use PostgreSQL transactions for authoritative reservations and an append-only usage ledger. Use Decimal and versioned model rates, currency conversion and effective dates. Keep provider-reported input, output and any separately priced categories without double counting.

Before each billable attempt reserve a conservative input and bounded output allowance under a short atomic transaction. Enforce that output limit upstream. Never hold database locks during generation. Settle once per attempt using reported usage, including retries, fallbacks and repairs. Recheck capacity for additional attempts. Track missing usage on disconnect or timeout as pending with a reconciliation job and a defined recovery policy. Never claim an estimate is exact. Cache hits incur zero new generation spend. Keep billing independent of trace delivery.

Verify concurrent last-rupee races, two keys sharing one budget, different key RPM windows, zero budget, reset boundaries, cancellation, duplicate settlement, missing usage and actual provider counts for both streaming and non-streaming. Show a worked synthetic INR calculation with expected ledger rows.
```

## Phase 06 | Semantic cache

```text
Implement real embeddings with a pinned local sentence encoder, warm it outside the request path, bound CPU concurrency and use pgvector cosine similarity. Make TTL and threshold configurable per team. Start with exact vector search within a scoped partition and benchmark before adding approximate indexes. Define eligibility narrowly for low-risk, deterministic single-turn informational chat. Exclude tools, refunds, sensitive or redacted data, live facts, multi-turn conversations, schemas, evals and chaos. Prefer a miss when uncertain.

Perform auth, RPM and policy checks before lookup. Scope by team, resolved model, route/policy version, prompt version, system instructions, locale, generation settings and embedding revision. Require agreement on entities, numbers and negation. Never store errors, partial streams or fallback answers under the primary model. Generate fresh request IDs for hits and replay valid SSE when appropriate. Bypass unavailable cache components within a short timeout. Expose hits, misses, bypass reasons and hits/(hits+misses).

Verify a paraphrase hit with the real encoder, TTL expiry, changed thresholds, identical prompts across teams, opposite intent, changed amount, updated prompt, changed model and concurrent misses. Create a small labeled positive/negative dataset, report false hits and choose a threshold from measurements.
```

## Phase 07 | Traces and dashboard APIs

```text
Instrument the full request lifecycle, including early refusals, cache hits, cancellations, errors and streaming completion. Use a generated request ID in response headers. Record route decision, team, key prefix, provider/model attempts, normalized error codes, prompt version, tokens, INR, billing state, first-token and total latency, cache result, repair, fallback and agent correlation IDs. Exclude message bodies and secrets.

Enqueue sanitized metadata with put_nowait into a bounded local buffer. A background publisher writes to Redis Streams. A separate consumer group batches idempotent PostgreSQL inserts, acknowledges after commit, reclaims abandoned messages and quarantines poison events. Add monitoring for queue depth, drops, consumer lag and retries. Explain the possible loss window during overload or process crashes. Trace delivery must never block a response or be required for billing.

Build authenticated paginated trace list/detail and aggregate endpoints with scoped team and date filters, p50/p95, error rate with stated denominator, cache hit rate, provider health and spend by team from the ledger. Verify with a fixed dataset, duplicate events, stopped workers, unavailable trace transport, queue saturation, a failed stream and restart recovery. Distinguish a trace transport outage from an RPM-store outage.
```

## Phase 08 | Prompt registry and asynchronous evals

```text
Implement team-owned prompts, immutable numbered versions, typed variables, safe interpolation without arbitrary code, previews, diffs, active-version pointers, audit history, atomic promotion and rollback. Resolve the active version at runtime, invalidate caches and pin the resolved version per request. Provide a typed client helper for registry-backed calls without breaking ordinary SDK requests.

Add versioned datasets and queued eval jobs with progress, cancellation, bounded concurrency, retries and idempotent case IDs. Seed two refund classification prompts and at least 20 synthetic labeled cases covering eligible, denied, ambiguous and escalation outcomes. Run the full 2 prompt versions × 2 distinct models × all cases through the gateway using a dedicated budgeted eval identity. Disable cache and silent model substitution for comparisons. Never count a fallback as the candidate being measured. Store per-case expected and actual labels, status, accuracy, p50/p95 latency, token counts and total INR. Count failed cases as incorrect and show coverage. Use deterministic scoring and export results.

Verify missing variables, concurrent promotion, rollback without redeploy, worker restart, repeated jobs, all four result cells and a known scoring fixture. Provide an opt-in live comparison with estimated cost before execution. Label fixture and live results separately.
```

## Phase 09 | Refund-resolution agent

```text
Build a separate FastAPI reference app with a server-side OpenAI SDK client pointed exclusively at the gateway. Give it only a scoped Tomato key and no provider keys. Use the promoted prompt and a bounded real model/tool loop. Seed mock PostgreSQL orders and refunds with synthetic customer identities. Implement lookup_order, check_refund_eligibility and issue_refund plus escalation. Treat model arguments and tool results as untrusted. Enforce customer ownership, order state, amount limits, refund policy and explicit confirmation in server code. Use transactions and unique idempotency keys to prevent duplicate refunds. Never move real money.

Expose a conversation API, confirmation action and sanitized tool timeline linked to gateway request IDs. Preserve the conversation across turns and keep actual order facts out of semantic cache. Include a demo script for an eligible order, denied order, ambiguous request and duplicate confirmation.

Verify a real tool-call round trip via each provider when authorized, fallback before a tool call, cross-customer denial, repeated confirmations, malicious instructions in an order note, loop limits and trace correlation. Assert the agent cannot call a provider directly.
```

## Phase 10 | Next.js operations console

```text
Use the installed frontend-design plugin for the UI direction and implementation. Inspect available plugins first. Use relevant accessibility, browser testing or React review tools if available. If absent, continue with the following design brief and state what you used. Check React Bits component source and licensing. Keep the requested styling stack and avoid bringing in a second CSS framework.

Build a working internal operations console called Tomato. At 1440px use a narrow left navigation, a compact team and time-range bar, warm off-white canvas, dark ink text, tomato-red accent, tabular numbers and restrained dividers. Prioritize a readable latency chart with p50 and p95, a ranked spend table in INR and a live request table. Show provider health and remaining budget above the fold. Clicking a trace opens an accessible drawer showing the ordered attempts, reason for fallback, token and cost breakdown and timing. Design a specific question into each page, such as “Why was this request expensive?” Avoid a marketing landing page.

Deliver in three increments. First create the shell, authenticated session, design tokens, typed API client, overview and traces. Next implement teams, one-time key reveal, rotation, revocation, budgets, route priority, provider health, cache controls and blocked topics. Finally implement prompt editor with variable preview and version diff, promote/rollback, eval launch and four-cell comparison, and a refund playground with confirmation, tool timeline and trace links. Use real API data and label seeded demo data. Include loading, empty, error, stale and permission states. Never persist provider or admin secrets in client storage.

Use SCSS Modules for layout and tokens, Framer Motion for drawers and transitions, GSAP for one route timeline replay, a React Bits component for a restrained numeric transition, and a lazy client-only React Three Fiber scene for an optional provider topology view. Include a static accessible equivalent. Keep WebGL out of the initial overview bundle. Respect reduced motion, dispose of animations and avoid two libraries controlling one element.

Verify responsive layouts at 390, 768 and 1440 pixels, keyboard focus, chart alternatives, error handling and no hydration errors. Run typecheck, lint, production build and Playwright workflows for key creation, a budget edit, fallback trace inspection, promotion and a confirmed refund. Inspect screenshots and fix overflow or unreadable states.
```

## Phase 11 | Contract audit and performance

```text
Write a black-box evaluator using only the public base URL and the exact hooks. Create teams with different constraints, list providers, send model auto and a random unknown model, exercise each fail-provider name on fresh requests, parse SSE with tools, check 429s, blocked topics and isolation. Verify fallback provider identity via traces. Repeat with the flag off to check hooks are absent and chaos is ignored. Run unit, integration, browser and authorized live tests. Fix observed failures before tuning.

Build a repeatable 50-concurrent-stream test with a separate deterministic streaming upstream and cache disabled. Synchronize clients, verify actual overlap and complete SSE, warm up and run at least three trials. Instrument monotonic timestamps per request. Measure ingress to first downstream event minus the matching upstream wait to first event. Separately report full-stream elapsed time minus measured upstream wait intervals, avoiding overlap and double subtraction. Report both definitions, raw end-to-end latency, sample count, errors, hardware, versions and concurrency. Do not subtract aggregate percentiles. Target gateway overhead p95 under 50 ms. Record measured numbers in README with reproducible commands, identifying synthetic versus live upstream. If missed, profile and rerun without disabling guardrails, accounting or tracing.

Run outage drills for a slow provider, provider 429, trace consumer downtime and database contention. Identify the first observed bottleneck and distinguish a 10x capacity hypothesis from actual measurements.
```

## Phase 12 | Deployment and evaluator walkthrough

```text
Prepare a reproducible deployment with TLS, SSE-friendly proxy settings, private Redis/PostgreSQL, migration and rollback commands, health checks, secret injection, admin authentication and separate normal/evaluator configurations. Enable TOMATO_EVAL_ENABLED=true on the evaluator deployment only. Bound test-key spend, monitor it and document cleanup. Provide a public base URL smoke script and a GitHub Actions workflow with no secrets in fork tests. Check tracked files and history for accidentally committed sensitive material before publication.

The public GitHub repository must be newly created after the brief unlocks. Verify the actual unlock timestamp and repository creation timestamp when available. Do not infer eligibility from a commit date. If authorization, hosting, credentials or unlock time are missing, clearly list outstanding external steps. Never fabricate a public URL or claim deployment from local checks.

Write a concise README with architecture, service ownership, quickstart, environment variables, exact SDK and PowerShell examples, test hooks, model pricing assumptions, measured benchmark table, eval matrix, limitations and demo instructions. Map every scoring row to source files, tests and evidence. Mark gaps honestly. Include a five-minute demo and answers grounded in this code for the four walkthrough questions below. Rerun the public contract suite after deployment when authorized.
```

### Five-minute demonstration

| Time | Action | Evidence |
|---|---|---|
| 0:00–0:45 | Create a team and stream an auto request | SDK output and matching trace |
| 0:45–1:30 | Force the preferred provider down | Successful fallback and ordered attempts |
| 1:30–2:15 | Show a blocked request, a safe paraphrase hit and a low-budget rejection | Policy result, isolated cache and ledger |
| 2:15–3:10 | Compare two prompts on two models and promote one | Real run IDs and next request's version |
| 3:10–4:20 | Resolve and confirm a mock refund twice | Tool calls, one refund row and linked traces |
| 4:20–5:00 | Show spend and latency, then the load test | Dashboard and measured p95 |

### Walkthrough questions

1. Where does the hot path end? Identify synchronous checks, provider streaming, settlement guarantees and the exact handoff to the trace publisher.
2. How does the breaker recover? Show the state transitions, shared probe lease, clock-based tests and request-local chaos isolation.
3. How do you prevent a wrong cache hit? Show an accepted paraphrase beside a rejected negation, different amount and different tenant. Explain residual risk.
4. What breaks first at 10×? Use measurements of pool waits, encoder saturation, ledger contention, provider quotas and queue lag. Name the first change you would test.

## Phase 13 | Optional extensions, one at a time

```text
Read the Phase 12 evidence table first. Fix mandatory gaps before starting bonuses. Implement one selected extension per session, with a test, UI or CLI demonstration and measured evidence. Default to A.

A. Extend the Hindi guardrail fixtures to cover mixed Devanagari and Latin numerals, Hindi context words and spaced phone numbers. Report precision and recall on held-out synthetic examples including benign numbers.
B. Add a read-only MCP server exposing scoped aggregate spend and latency tools. Demonstrate “Which team spent the most yesterday?” using Asia/Kolkata calendar boundaries, an authorized admin role and no raw prompts or arbitrary SQL.
C. Add stable A/B assignment by team and pseudonymous session, with exposure counts, error rate, latency, cost, outcome metrics and rollback. Partition cache by variant.
D. Add opt-in sampled shadow traffic via a bounded queue with separate spend limits. Send only sanitized eligible prompts. Disable side-effecting tools, never delay or replace the production answer, and report paired quality, latency and INR differences.
```

## Recovery prompt for a failed phase

```text
Read the failing output and reproduce it with the smallest relevant test. Identify the specific cause, add a regression test, make the smallest coherent fix and rerun the phase checks. Preserve the required contract. Do not hide errors by disabling tests, relaxing budgets, replacing real adapters with mocks or removing safety checks. Update docs/progress.md with the result and any check still pending.
```

