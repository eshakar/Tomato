# Shadow traffic

A team can copy a sample of its answered requests to a candidate model, to see how that model would do on real traffic before routing to it. The copy is sent only after the production answer is finished. The comparison is stored as numbers only: no prompt or answer text is kept.

## Turning it on

```http
PUT /api/admin/teams/{team_id}/shadow
{"model": "gemini-3.5-flash-lite", "sample_rate": 0.1, "monthly_budget_inr": "200"}
```

- `model` must be in `shared/catalog.json`.
- `sample_rate` is the share of eligible requests copied, above 0 and at most 1.
- `monthly_budget_inr` is the shadow spending limit.

The first `PUT` creates a team of kind `shadow`, owned by the team. Every shadow call is reserved and settled against that team through the normal ledger (`tomato_reserve`), so the shadow budget is separate and production budgets never pay for shadow calls. The shadow team has no key. It is not listed with standard teams and cannot have shadow traffic of its own.

`GET .../shadow` shows the settings and this month's shadow spending. `DELETE .../shadow` stops copying at once and keeps the results. Each change is audited (`shadow.configured`, `shadow.stopped`). A trigger notifies `tomato_config`, so every gateway reloads the settings.

## What is copied

A request is copied only if all of these hold:

- Its team is a standard team that has opted in, and the request falls inside the sample.
- The production model answered it. Cache hits are not copied, and failed requests never reach this point.
- It has no tools. The candidate gets no tools, so it can never ask for an action, and a conversation that depends on tool results is not copied.
- It carries no `X-Tomato-Chaos` header.
- It was not sent to the candidate model itself, and the answer has text.

The copy is the redacted request (`SafeChatRequest`) that production received, unchanged apart from the model. Streaming, `stream_options`, `tools`, `tool_choice` and `parallel_tool_calls` are removed. Only the candidate may answer it (a strict route): there is no fallback.

## Never in the production path

- `offer()` runs after the last byte of the answer is ready. It is synchronous. It reads the settings from memory, samples, and calls `put_nowait` on a bounded queue (`TOMATO_SHADOW_QUEUE_SIZE`, default 50). If the queue is full, the copy is dropped and counted.
- Settings not yet in memory are loaded in the background, and that request is not copied. So the first request after a change is never copied.
- A few workers (`TOMATO_SHADOW_WORKERS`, default 2) send the copies. Copies still waiting when the gateway stops are dropped.
- The candidate is called through the same dispatcher and metering as production. The breaker is read-only, though: a model whose breaker is open, or under a probe, is not called. Shadow successes and failures never open, close or probe a breaker, and never change the speed figures used for routing.
- Production answers are never replaced, and production headers are unchanged.

## What is stored

Each copy produces one row in `shadow_results` with:

- the status: `answered`, `failed`, `over_budget`, `paused` or `unsupported`;
- the two model IDs, and whether production streamed;
- both call times;
- the similarity;
- whether a JSON schema was asked for, and whether each answer met it;
- refusals, the shadow finish reason, and both answer lengths in characters.

Both times cover the answering provider call only, from sending it to its last output. They leave out the gateway's own work, ledger holds and earlier failed attempts.

Similarity is the cosine between the cache encoder's vectors for the first `TOMATO_SHADOW_SCORE_CHARS` characters (default 2000) of each answer. It measures agreement with production, not correctness. It needs no extra model call.

INR comes from the ledger, joined by request ID: the production request on the team, and the shadow request on the shadow team.

## The report

`GET /api/admin/teams/{team_id}/shadow/report?from=&to=` (default: the last 7 days, at most the reports' maximum range) groups results by production and shadow model. Each group gives:

- the statuses;
- latency p50 and p95 for each side, and the paired difference (shadow minus production): mean, 95% interval and median;
- INR for each side, and the paired difference per request;
- quality:
  - the mean similarity and its 10th percentile;
  - the share of pairs at 0.8 or above;
  - refusals on each side;
  - shadow answers cut off at the output limit;
  - schema validity on each side;
  - the median length ratio.

The report also gives everything the shadow team was charged in the range, and the gateways' counts of copies queued, dropped and skipped, with the reasons.

## Demonstration

```powershell
powershell -ExecutionPolicy Bypass -File scripts\shadow-demo.ps1 -BaseUrl http://127.0.0.1:8080
```

The demo does the following:

1. Makes a demo team.
2. Measures production latency with shadow traffic off, then on. The requests include streamed ones and one with a tool.
3. Prints the paired report.
4. Lowers the shadow budget to zero and shows copies stopping at the limit while production still answers.
5. Stops shadow traffic and deactivates the team.

With fixture providers, the numbers show the mechanism working, not how the models compare.

## Limits

- The queue is in memory in each gateway. Copies waiting during a restart are lost, and each gateway samples on its own.
- The shadow worker shares the gateway's process. In the local demo, production p50 rose by 2 to 4 ms with every request copied (see progress.md). A lower sample rate or fewer workers reduces this.
- Similarity compares meaning with the production answer. A candidate that is better than production scores the same as one that is worse in a different way.
- Requests with tools are never compared.
- There is no console screen yet. The admin API and the CLI demo are the interface.
