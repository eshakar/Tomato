# Walkthrough answers

Answers to the four walkthrough questions, from the code as it is. Paths are under `python-tomato/`. Measurements are synthetic unless a line says otherwise: the provider was a local stand-in, and **no live provider call has been made**.

## 1. Where does the hot path end?

A chat request passes these steps in order. Each one can refuse it before a provider is called.

1. **Trace layer.** `TraceRequests` (`apps/gateway/traces.py`) wraps the route as the outermost ASGI layer and starts a `Trace` for the request.
2. **Key.** `authenticate` (`apps/gateway/app.py`) hashes the bearer key and resolves it through the team directory (`apps/gateway/directory.py`): a short-lived in-memory copy, read from PostgreSQL on a miss and cleared by PostgreSQL notifications when a key or team changes.
3. **Rate limit.** `RateLimiter.take` counts the request first, in Redis, so even a request refused later counts once.
4. **Prompt and redaction.** `apply_prompt` fills in a promoted prompt, and `guard` (`apps/gateway/guardrails.py`) redacts personal details and refuses blocked topics. Nothing reads the text before this.
5. **Route.** `plan_route` (`apps/gateway/routing.py`) ranks models by the team's policy, minus any chaos target.
6. **Cache.** `SemanticCache.look_up`: encoder, vector search, word rules, at most 250 ms. A hit is answered here, with no provider call and no ledger entry.
7. **Hold.** Before each provider call, `Meter.hold` (`apps/gateway/metering.py`) reserves the worst-case cost with one call to the PostgreSQL function `tomato_reserve`, inside the team's lane (a third of the connections). Over budget means 429, and nothing is sent.
8. **Provider.** `Dispatcher` (`apps/gateway/dispatch.py`) calls the first model whose breaker allows it, and falls back on a transient failure. For a stream, the gateway waits only for the **first event** before answering 200. Everything after that is relayed as it arrives (`EventStream` in `apps/gateway/completions.py`).

**Settlement guarantees.** Each attempt's hold is closed exactly once, by whichever comes first (`Hold._close`):

- the reported usage at the end of the stream or reply (`settle`, through `tomato_move`);
- a failure that cannot have been billed (`release`);
- a failure that may have been billed, a disconnect or a timeout (`mark_pending`).

Closing runs as its own task, retried after 0.2, 1 and 5 seconds, and is shielded from the request being cancelled. The answer does not wait for it longer than the dependency timeout. If it never succeeds, `reconcile_forever` in every gateway charges the full hold once its review time passes. `usage_ledger` is append-only, and the application role cannot update or delete it (`tests/test_db_roles.py`). Tests: `tests/test_metering.py`, and `scripts\drills.ps1` checks the ledger after each outage drill.

**The handoff.** The hot path ends in the `finally` of `TraceRequests.__call__`, after the last byte has gone to the client: `publisher.offer(trace.event(...))`, which is `asyncio.Queue.put_nowait`. It never waits. If the buffer is full the trace is counted as dropped and the request is unaffected. A background task, `TracePublisher.run_forever`, batches events into a Redis stream, and the trace worker stores them. Measured trace lag, from the end of a request to its row being stored: p95 26 to 60 ms in the three configurations of the [hot-path run](#measured-on-22-december).

## 2. How does the breaker recover?

`apps/gateway/health.py`: one breaker per model, shared by every gateway through Redis. Each transition is one Lua script, so it is atomic across gateways.

- **Closed → open.** A transient failure (429, unavailable, timeout, connection error or an invalid response) is added to a sorted set with the time. When 5 fall inside 30 seconds (`TOMATO_BREAKER_FAILURE_THRESHOLD`, `TOMATO_BREAKER_WINDOW_SECONDS`) the breaker opens. A late failure from a call made before it opened changes nothing.
- **Open.** Nobody calls that model for 30 seconds (`TOMATO_BREAKER_OPEN_SECONDS`). Requests fall back to the next model at once rather than wait.
- **Half-open, with one probe.** After the pause the first `acquire` gets a lease with a random token, and everyone else still sees it open. The lease outlives any one attempt, so if a gateway dies mid-probe, another probe follows when the lease ends.
- **Probe result.** Success with the right token closes the breaker and clears the count. Failure reopens it for another full pause. A probe that ends without evidence, because it was cancelled or could not be afforded, only gives the lease back.
- **Clock.** The scripts read Redis's `TIME`, so every gateway uses one clock. Tests pass their own time instead and move it forward. `test_breaker_opens_recovers_and_reopens` in `tests/test_routing.py` checks: 4 failures are not enough, the 5th from another gateway opens it, 29.9 s later it is still open, at 30 s exactly one of 20 simultaneous requests gets the probe, a failed probe reopens it, and success closes it. Also `test_late_results_and_lost_probes`, `test_a_cancelled_probe_gives_its_lease_back` and `test_redis_clock_is_used_without_a_test_clock`.
- **Without Redis.** Every model counts as healthy. Losing the breaker must not stop requests.

**Chaos stays in its request.** `X-Tomato-Chaos: fail-provider=<name>` is read only when `TOMATO_EVAL_ENABLED=true` (`parse_chaos`). It removes that provider from this request's route before any call. The provider is never contacted, so the breaker records nothing and other requests are unaffected (`test_chaos_skips_a_provider_for_one_request_only`). A chaos request bypasses the cache, so a hit cannot hide it (`tests/test_cache.py::test_chaos_is_never_hidden_by_a_hit`). Retries cannot hide it either, because the named provider is out of the plan for every attempt (`test_chaos_provider_is_not_used_even_when_the_other_one_is_down`).

Drill on 22 December, Linux CI with real Redis, before Groq replaced OpenAI (the provider was synthetic either way): with OpenAI silent for 30 s, all 50 requests were answered by Gemini, and 10 tried OpenAI before its breaker opened. Afterwards OpenAI answered 25 of the next 30.

## 3. How do you prevent a wrong cache hit?

Three gates in `apps/gateway/cache.py` and `apps/gateway/questions.py`, each of which must pass:

1. **Eligible at all.** No personal details (after redaction), no tools, no JSON schema, no sampling temperature, a single user question, no chaos, and a plain question that asks for nothing time-sensitive ("today", "price", "latest" and similar go to a model).
2. **Same scope.** Team, model, mode, route settings, blocked topics, system text, generation settings, `Accept-Language`, prompt version, encoder revision and rules version are hashed into the scope. Only answers in that exact scope are searched.
3. **Similar meaning, then same question.** pgvector finds the closest answers by cosine similarity, at least 0.85 by default. Both questions are then rewritten into plain words, and numbers, negation, names and the remaining words must match in order. Any difference the rules cannot explain is a miss.

| Pair | Result | Test |
|---|---|---|
| "What is photosynthesis?" then "Can you explain what photosynthesis is?" | Hit, similarity 0.9x, one provider call, `usage` 0 | `test_cache.py::test_a_paraphrase_is_answered_without_a_provider` |
| "Why is sugar good for plants?" then "...not good..." | Miss, reason `negation` | `test_cache.py::test_a_near_miss_gets_its_own_answer`, with the threshold lowered to 0.5 so only the rules can refuse |
| "What is 15 percent of 200?" then "...of 250?" | Miss, reason `numbers` | same test |
| The same question from another team | Miss, `no_match`: another scope | `test_cache.py::test_teams_never_see_each_others_answers` |
| "Convert miles to km" then "km to miles" | Miss, `wording`, though similarity is above 0.99 | `test_questions.py::test_similarity_alone_would_be_wrong` |

On 110 hand-written pairs, similarity alone at 0.85 gave 14 false hits in each half. With the rules there were none, and 16 of 20 held-out paraphrases still hit ([architecture](architecture.md#measurements)).

**Residual risk.** Two questions that differ in a way the rules do not know, such as a domain word with no synonym entry, can still share an answer. The pairs were written by the same author as the rules, and only English is handled. Limits on the damage: answers live an hour by default, only complete answers from the chosen model are stored, and an admin can clear a team's cache at once (`DELETE /api/admin/teams/{id}/cache`). A team can turn the cache off or raise its threshold.

## 4. What breaks first at 10×?

### Measured on 22 December

`python -m devtools.hot_path_lab`: one gateway with stopwatches around its shared resources (`devtools/hot_path_probe.py`), 50 clients for 10 s per configuration, the synthetic provider (300 ms to the first of 40 events, 25 ms apart), embedded PostgreSQL and the fake Redis. The CPU check was 100.5 ms before and 90.9 ms after, about twice the Phase 11 runs, so compare these rows with each other, not with the speed table in the README. Milliseconds, p95:

| Configuration | Requests a second | Gateway CPU | Pool wait | Lane wait | Ledger reserve | Ledger close | Encoder | Trace lag |
|---|---|---|---|---|---|---|---|---|
| 10 teams, cache off | 26.3 | 0.45 cores | 46.0 | 0.01 | 112.0 | 97.5 | | 51.2 |
| 10 teams, cache on, mostly hits | 92.6 | 1.40 cores | 219.2 | 0.01 | 335.9 | 289.7 | 58.1 | 60.2 |
| 1 team, cache off | 29.5 | 0.52 cores | 0.01 | 119.3 | 30.2 | 32.9 | | 25.9 |

In the cache run, 887 of 1,079 requests were hits, 56 missed, and **136 (12.6%) bypassed the cache because the lookup gave up after 250 ms** waiting for the two encoder threads. No request failed in any configuration, and every hold was settled.

What this shows:

- **Database connections fill first.** At about 90 requests a second, one gateway's 15 connections are shared by ledger steps, cache searches and cache stores. Waiting for one reached 219 ms at p95, and ledger steps slowed with it.
- **The encoder saturates at the same rate**, but it fails safe: a timed-out lookup goes to a model. The cost is money and provider quota, not errors.
- **One busy team waits in its lane, not the pool.** With all load on one team, lane waits reached 119 ms while pool waits stayed near zero, so other teams would not have waited.
- **The trace queue is not close to a limit.** Lag stayed under about 60 ms at p95.

Phase 11 found the other limit: one gateway is one Python process on one core. At 200 streams it used 0.84 to 0.88 cores and some requests got 503s; four gateways handled 200 with 2.55 cores and no errors.

### At ten times

Ten times 50 open streams is 500, about 380 requests a second at this stream length. That was **not run**: on one laptop it would measure the laptop. From the measurements:

1. **Gateway CPU** first. About 20 gateway processes on 6 to 8 cores, extrapolated from four gateways at 200 streams.
2. **Then PostgreSQL connections.** 20 gateways of 15 connections need 300, above PostgreSQL's default of 100, and at this rate each gateway's pool is already where the cache run showed 219 ms waits. A pooler such as PgBouncer in transaction mode would be needed; the notification listener needs a session connection and would bypass it.
3. **Encoder threads**, if many requests are cacheable. Lookups that time out become paid provider calls.
4. **A hot team's row.** All reservations for one team update one row. The lane keeps that from stopping other teams, but the team itself queues. The evaluator pool is one such row for all evaluator teams.
5. **Provider quotas: not measured.** Groq returned 429 during the live runs of 23 December 2026 ([progress](progress.md)), but its limits were not measured. The 429 drill shows what happens when one provider refuses: its breaker opens and requests move to the other. If both refuse, requests fail with 429 or 503.

**The first change to test:** more gateway processes, each with a pool sized for its share of the database, behind PgBouncer. Measure it with `hot_path_lab` and `scripts\load.ps1 -Gateways 4` on a separate database server, watching pool wait and lane wait, before changing any code.
