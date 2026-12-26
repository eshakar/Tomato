# Architecture

## Request path and background workers

Solid lines are synchronous. Dotted lines are background work that a response never waits for.

```mermaid
flowchart LR
  client([API client or browser]) --> proxy[Caddy: single public origin]

  subgraph hot[Request path]
    proxy -->|/v1/*| gateway[Gateway]
    gateway --> pg[(PostgreSQL + pgvector)]
    gateway --> redis[(Redis)]
    gateway --> providers{{Groq and Gemini}}
  end

  proxy -->|/api/eval, /api/admin, /api/health| control[Control API]
  proxy -->|/api/refunds/*| refund[Refund app]
  proxy -->|everything else| web[Next.js UI]
  control --> pg
  control --> redis
  refund -->|/v1, like any client| gateway
  refund --> pg

  subgraph background[Background workers]
    trace[Trace consumer]
    evals[Eval worker]
  end
  gateway -.->|Redis Stream| trace
  trace -.-> pg
  control -.->|queued runs in PostgreSQL| evals
  evals -.->|like any client| gateway
```

## Startup order

1. PostgreSQL and Redis become healthy.
2. The one-shot `migrate` job (`python -m shared.migrate`) runs as the database owner. It applies Alembic migrations under an advisory lock, unless the schema is newer than this release, then creates or updates the `tomato_app` role and its rights, and exits.
3. `setup-refunds` gives the refund agent its team, key and prompt if they are missing, and exits.
4. The five Python processes start, connected as `tomato_app`. Each is ready only when both stores answer and the schema is current.
5. The proxy opens once the gateway, control API, refund app and UI are healthy.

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

All under `/api/admin`, with `Authorization: Bearer <TOMATO_ADMIN_TOKEN>` or a [console session](#operations-console).

| Method and path | Purpose |
|---|---|
| `POST /teams`, `GET /teams?kind=&limit=&offset=` | Create and list teams |
| `GET /teams/{id}`, `PATCH /teams/{id}` | Read or change a team. `expected_version` guards against overwriting someone else's edit. |
| `GET /teams/{id}/keys`, `POST /teams/{id}/keys` | List prefixes, issue a key |
| `POST /teams/{id}/keys/{key_id}/rotate` | Replace a key, with optional `overlap_seconds` |
| `DELETE /teams/{id}/keys/{key_id}` | Revoke a key |
| `GET /teams/{id}/usage` | This month's spending, holds and what is left |
| `GET`, `PUT`, `DELETE /teams/{id}/shadow` | Shadow traffic settings: candidate model, sample rate, separate monthly budget. See [shadow.md](shadow.md) |
| `GET /teams/{id}/shadow/report?from=&to=` | Paired latency, INR and quality differences, numbers only |
| `GET /teams/{id}/ledger?before_id=&limit=` | Ledger entries, newest first |
| `GET /teams/{id}/cache?days=` | Hits, misses, hit rate and bypass reasons |
| `DELETE /teams/{id}/cache` | Forget every cached answer of a team, for example a wrong one |
| `GET /teams/{id}/prompts`, `POST /teams/{id}/prompts` | List prompts, add one |
| `GET /teams/{id}/prompts/{name}` | A prompt with its versions |
| `POST /teams/{id}/prompts/{name}/versions` | Save a new version. It is not used until promoted |
| `POST .../versions/{number}/preview`, `POST /teams/{id}/prompts/preview` | Fill in a saved version or a draft, without calling a model |
| `GET .../{name}/diff?before=&after=` | Compare two versions |
| `POST .../{name}/promote`, `POST .../{name}/rollback` | Change the active version. `expected_active` guards against overwriting someone else's change |
| `GET .../{name}/releases` | Every promotion and rollback |
| `GET /teams/{id}/datasets`, `POST /teams/{id}/datasets`, `GET .../{name}?version=` | Labelled cases. Saving under an existing name adds a version |
| `POST /teams/{id}/examples/refunds` | Add the example prompt and dataset. Repeating it changes nothing |
| `POST /teams/{id}/evals/estimate` | The most a run could cost. Starts nothing |
| `POST /teams/{id}/evals`, `GET /teams/{id}/evals` | Queue a run, list runs |
| `GET .../evals/{run_id}`, `/results`, `/export?format=csv\|json` | Progress and the comparison, every case, a file |
| `POST .../evals/{run_id}/cancel` | Stop a run |
| `POST /refund-demo/customers` | Make an invented customer with six mock orders. Returns that customer's token once, valid for a day |
| `GET /audit?team_id=&before_id=&limit=` | Read the audit trail |
| `POST /session`, `GET /session`, `DELETE /session` | Sign in to the console, see who is signed in, sign out |
| `GET /catalog` | The models a team can use, with today's prices in rupees |
| `GET /metrics/budgets` | This month's budget of each active team, closest to its limit first, and the evaluator pool: budget, spent, held, left, active and expired evaluator teams, teams made in the last hour |
| `GET /traces`, `GET /traces/{request_id}` | List requests, or see one with its attempts and ledger lines |
| `GET /traces/health` | How well traces are travelling: buffers, waiting entries, drops, retries |
| `GET /metrics/summary`, `/series`, `/providers`, `/spend` | Figures for a date range. See [Traces](#traces-and-figures). |

`GET /v1/tomato/probe` shows a team key its own team and settings. It uses the same key check as chat completions.

`allowed_models` accepts only names from the model catalogue.

### Evaluator hooks

`POST /api/eval/team` and `GET /api/eval/providers` exist only when `TOMATO_EVAL_ENABLED=true`. They need no credentials, so three things bound abuse: teams expire after 24 hours (`TOMATO_EVAL_TEAM_TTL_HOURS`), one deployment creates at most 1,000 an hour (`TOMATO_EVAL_MAX_TEAMS_PER_HOUR`), and production refuses to start with the flag on. A caller may still request any budget, so all evaluator teams together also share one: INR 1,000 a month by default (`TOMATO_EVAL_MONTHLY_BUDGET_INR`). `python -m apps.control.cleanup` retires expired evaluator teams: it deactivates them, revokes their keys and deletes their cached answers, and keeps their rows, ledger and traces ([deployment](deployment.md#cleanup)).

### Defaults for a new team

60 requests a minute, 2,000,000 tokens and 500 INR a month, cheapest route, every model, cache on for 1 hour at 0.85 similarity, no blocked topics.

## Chat completions

`POST /v1/chat/completions` checks the key, validates the body, picks a model, and calls that provider's adapter.

**Choosing a model.** [catalog.json](../python-tomato/shared/catalog.json) lists models and what each can do. `TOMATO_CATALOG_PATH` replaces it, and must be set for both the gateway and the control API. A listed name is used if the team may use it and it can handle the request. Any other name, including `auto`, uses the team's route strategy. The response's `model` is always the one that answered.

**Limits by model, from the providers' documentation (Gemini 21 December, Groq 22 December 2026):**

- Groq replaced OpenAI on 22 December 2026, as the user chose. Groq hosts two production text models, gpt-oss-20b and gpt-oss-120b. Both use tools, at any of their reasoning efforts (`low`, `medium`, `high`), but never several tool calls at once.
- Groq refuses `logprobs`, `top_logprobs`, `logit_bias`, `n` above 1 and `messages[].name`. The gateway already refuses the first four, and the Groq adapter removes `name`. It also turns a `developer` message into `system`, which Groq documents, and asks gpt-oss not to return its reasoning text, which the gateway would never pass on.
- Not confirmed in Groq's documentation, and so live checks: usage at the end of a stream (`stream_options.include_usage`), and `max_completion_tokens`. Without reported usage a call is charged its full hold, so a gap costs money but never goes unbilled.

**Unsupported options.** Options that would change the answer, such as `logprobs`, `n` above 1, images and audio, get a 400 that names the field. Options that would not, such as `user` and `metadata`, are accepted and not forwarded.

**Tool calls.** Every call gets one id and one index, even when Gemini sends none. Gemini also needs its "thought signature" back on the next turn. It travels in `extra_content` on the tool call, which the OpenAI SDK returns by itself. If a client drops it, the gateway sends the placeholder Google documents.

**Streaming.** The 200 is sent only once the provider produces output, so an early failure keeps its real status. A later failure sends an `error` event, with no `finish_reason` and no `[DONE]`, and the SDK raises an exception. Usage is always requested from the provider, but shown only to clients that ask. If the client leaves, the provider connection is closed.

**Provider failures**

| What happened | Client sees |
|---|---|
| Provider refused the request | 400 `provider_rejected_request` |
| Every usable model failed, is paused by its breaker, or is excluded by chaos | 503 `all_providers_unavailable`, with `Retry-After` when known |
| 300 s passed in total | 504 `provider_timeout` |
| Only bad provider keys or model names | 502 `provider_misconfigured` |
| A stream broke after output began | An `error` event in the stream, such as `provider_unavailable` |

Logs record the provider, kind of failure, status and short error code. They never include prompts, replies or the provider's error text.

A single failure is normally invisible to the client, because another model answers. See below.

**Fixture mode** replaces the network, not the adapters, and imitates each provider's quirks. Its text replies start with `[fixture:...]`, and every response carries `X-Tomato-Provider-Mode`.

## Guardrails

Every chat request is redacted, then checked for blocked topics, before a model is chosen. The cache comes after this step too, and traces hold no message at all. Only this step can create the request type that the dispatcher accepts, so the type checker refuses code that skips it.

### Personal details

Emails, Indian and international phone numbers, Aadhaar numbers and PANs become placeholders such as `[PHONE_1]`. The same value gets the same placeholder throughout a request, so a model can still tell two people apart. Clients see the placeholders in replies: the originals are not put back. `X-Tomato-Redactions` counts what was replaced.

- **Where:** all message text, names, tool descriptions and schemas, tool arguments and results, response schemas and stop strings. Devanagari and other digits are recognised.
- **JSON** inside text stays valid JSON, with its layout unchanged.
- **Identifiers** such as function and property names are never altered. One that looks like personal data is refused with 400 `sensitive_identifier`. Tool call IDs that do are renamed consistently.
- **Order numbers:** plain digits labelled as an order, invoice, ticket, tracking, transaction, PNR, shipment, customer, reference or model number, in English or Hindi (including the short "नं"), are left alone. `+91` numbers are always redacted.
- **Spaced phones:** ten digits starting with 6 to 9 count as a phone in common groupings, such as `98765 43210` or `9876 54 3210`. Spaced any other way, as in `98 76 54 32 10`, `98765 - 43210` or one digit at a time, they count only after a word that says so, such as phone, फ़ोन, मोबाइल, कॉल or नंबर.
- **Measured** on made-up Hindi and mixed-script examples with `scripts\redaction.ps1` (see [progress](progress.md#phase-13-evidence-hindi-redaction-22-december-2026)).
- **Logs** pass through the same patterns as a last resort. The proxy keeps no access or error log, and HTTP libraries log only warnings and errors.

**What it misses.** This is pattern matching, not understanding.

- Names, postal addresses, bank, card, passport and Aadhaar virtual ID numbers, UPI IDs and dates of birth.
- Details written in words ("nine eight seven…", "raj at example dot com"), split across messages, encoded, or in images.
- A phone number that someone labels as an order number.
- An unlabelled 12-digit Aadhaar number with a wrong checksum, as in a typing mistake.
- Gemini thought signatures and tool call IDs with nothing recognisable in them pass through, because they are opaque.

It can also redact too much: an unlabelled 10-digit number starting with 6 to 9 is treated as a phone number. So are ten spaced digits after "नंबर", which also means marks: "मेरे नंबर 65 72 80 91 88 आए" loses its marks. A spaced phone followed by more digits is only partly replaced.

### Blocked topics

A match returns 400 with type `policy_violation` and code `blocked_topic`. All user messages count, not only the last. System messages count too, except sentences that forbid something, such as "never discuss gambling".

Case, accents, invisible characters, look-alike letters, `g4mbling` and `g a m b l i n g` are undone first. Gambling, politics, weapons, drugs and cryptocurrency have a vocabulary, in English with some Hindi, that also catches paraphrases such as "put money on tonight's match", and ignores phrases such as "best bet". Any other topic matches only its own words and simple endings.

It misses paraphrases outside the vocabulary, other languages, and words split across message parts. It does not check replies or tool results.

### JSON schema output

A `json_schema` reply is checked by the gateway, whatever the provider promises. If it does not match, the model gets one repair request naming the places and rules broken. Its own earlier reply is redacted first. A second mismatch returns 502 `invalid_structured_output`, with a header that stops the OpenAI SDK from repeating the exchange. `usage` adds up both generations.

- **Schemas** may be up to 64 KB and 32 levels deep. `$ref` must stay inside the schema. `$id`, `$anchor`, dynamic references and `patternProperties` are refused. `pattern` runs on RE2, so look-around is not available.
- **Refusals and tool calls** are passed on unchecked, because they are not replies in the schema. A reply cut off by the provider's content filter keeps that finish reason but loses its text.
- **Schemas containing personal details** are redacted like everything else, and replies are checked against the redacted version.

**Latency.** A schema stream sends nothing until the whole reply has been generated and checked, and a repair roughly doubles that. The client then gets the reply in one chunk. Ordinary streams stay incremental.

## Routing and outages

**Filters first.** A model is left out if the team may not use it, or if it cannot handle the request's tools, reasoning effort or length. Length is estimated from the text, so a request near a limit can still be refused by the provider.

**Then ranking by the team's strategy:**

| Strategy | Ranks by | Then by |
|---|---|---|
| `cheapest` | Estimated rupees for this prompt plus 500 output tokens, or fewer if the request allows less | Quality, name |
| `fastest` | Median time to first token over the last 10 minutes, in 25 ms steps | Cost, name |
| `best_quality` | Versioned score in the catalogue | Cost, name |

A known requested model goes first if it passes the filters. The rest stay as fallbacks.

**What the numbers are.** Prices come from the providers' pages and carry start dates: Gemini 3.8 Flash doubles on 1 January 2027. Quality scores and starting speeds are operator settings, not measurements, because no published benchmark covering all four models was found. Measured speed takes over after five streams. Only streaming requests measure it.

**When a call fails:**

1. The next untried model is called at once, preferring another provider.
2. When every model has failed, a retry waits about 0.25 s, then 0.5 s, 1 s and so on, with random variation. A provider's `Retry-After` is respected up to 5 s. If it asks for more, that model is not retried.
3. It stops after 4 calls, or at the 300 s limit.

Rate limits, server errors, timeouts, broken connections and malformed replies are handled this way. A bad key or unknown model moves on without a retry. A request the provider calls invalid is returned to the client at once. Groq also answers 400 when its model wrote a broken tool call or broken JSON (`tool_use_failed`, `output_parse_failed`, `json_validate_failed`). Those count as malformed replies.

**No repeated output.** All of this happens before the first byte reaches the client. Once output has started, a failure ends the stream with an error event.

**Circuit breaker.** Each model has one in Redis, shared by all gateways. Five transient failures in 30 seconds open it, and the model is skipped for 30 seconds. Then one request, holding a lease, tries it. Success closes the breaker and failure opens it again. A late result from an older request changes nothing. If Redis is slow or down, every model counts as healthy.

**Chaos.** With `TOMATO_EVAL_ENABLED=true`, `X-Tomato-Chaos: fail-provider=<name>` excludes that provider from one request. It never touches the breaker. An unknown name gets a 400, so a typo cannot look like a passed test. With the flag off the header does nothing.

**Seeing the decision.** `X-Tomato-Route` and `X-Tomato-Attempts` show the strategy and each attempt, for example `groq/openai/gpt-oss-20b=chaos, gemini/gemini-3.5-flash-lite=ok`. The same facts are stored in the request's [trace](#traces-and-figures), and logged in case the trace is lost.

Every limit above is a `TOMATO_` setting in [config.py](../python-tomato/shared/config.py).

## Limits and money

Three limits, each a 429 with its own code. All are checked before a provider is called.

| Limit | Code | Counted | Resets |
|---|---|---|---|
| Requests a minute | `rate_limit_exceeded` | Per key, in Redis | Rolling 60 seconds |
| Tokens a month | `token_cap_exceeded` | Per team, in PostgreSQL | Midnight on the 1st |
| Rupees a month | `budget_exceeded` | Per team, in PostgreSQL | Midnight on the 1st |

Months follow `TOMATO_BILLING_TIMEZONE`, which is `Asia/Kolkata` by default. All three send `Retry-After`, except when a monthly limit is zero, because waiting would not help. Monthly refusals also tell the OpenAI SDK not to retry.

**Requests a minute.** Every request with a valid key counts once, on arrival, even if it is then refused as invalid or blocked. Requests refused by this limit do not count, so a client that keeps trying is let in as soon as there is room. If Redis is down, each gateway counts for itself, so the real limit is multiplied by the number of gateways. `/v1/tomato/probe` is not counted.

### How a call is paid for

1. **Reserve.** One call of the database function `tomato_reserve` holds the most the call could cost, or refuses it and writes nothing. PostgreSQL checks the budget and adds the hold in one step, so two requests cannot both take the last rupee. No lock is held while a model works.
2. **Call.** The reserved output limit is sent to the provider. If the client sets none, it is 8,192 tokens (`TOMATO_DEFAULT_MAX_OUTPUT_TOKENS`), and a longer reply ends with `finish_reason: "length"`.
3. **Settle.** The hold is replaced by the cost of the tokens the provider reported.

Every provider call is a separate attempt with its own hold: fallbacks, retries and JSON repairs too. If the preferred model no longer fits the budget, a cheaper one that does is used.

**What is reserved.** One token per byte of the request, which is more than any real count, at the dearest input price, plus the whole output limit. A small budget can therefore refuse a request that would have fitted. The error says how much was needed, and a lower `max_tokens` needs less.

**If the outcome is unclear:**

| What happened | Result |
|---|---|
| Provider returned an error status, or was never reached | `released`: no charge |
| Reply without usage, timeout, broken connection, or the client left | `pending`: the hold stays |
| The gateway died mid-call | `pending`, a minute after the request must have ended |
| `pending` for 15 minutes | `estimated`: the whole hold is charged |
| Usage arrives while `pending` | `settled` with the real numbers |

Google documents that 4xx and 5xx errors are not billed. We assume the same for Groq. An estimate is always labelled, and its token counts stay empty. If the database fails while settling, the client still gets its reply, and settling is retried for a few seconds. If the database is down before the call, the request gets a 503.

A call belongs to the month it was reserved in, even if its reply arrives in the next one.

**Prices.** The catalogue holds dated prices and exchange rates, chosen by the UTC date of the call. Each attempt stores the prices it was given, so a later change never alters history. Cached and cache-write tokens are part of the input and replace its price. Reasoning tokens are part of the output. Neither is added on top.

**One round trip each.** Reserving, settling, releasing and marking pending are each one call of `tomato_reserve` or `tomato_move` (migration 0009), a transaction by itself. Before, each was five or six statements, and a team's row stayed locked while they travelled. At 50 open streams that made reserving take 152 ms at the 95th percentile. Calls for one team, or for all evaluator teams, may use at most a third of a gateway's database connections, so a stuck budget row cannot stop the other teams.

**Records.** `usage_ledger` only ever grows: a trigger refuses changes, and a unique constraint refuses a second settlement. Adding up its `spend_inr` gives what was spent, and `hold_inr` what is reserved. `spend_accounts` keeps those sums ready, and tests check that the two always agree. Fixture spending has separate accounts, so it never uses up a real budget. None of this depends on traces.

### Worked example

Made-up prices: 1 USD per million input tokens, 0.10 cached, 1.25 cache write, 4 output, and 100 INR to the dollar. The team has INR 10. One request allows 1,000 output tokens and is at most 2,000 input tokens. `test_worked_example` runs this.

Each attempt reserves 2,000 × 1.25 + 1,000 × 4 = 6,500 millionths of a dollar, or INR 0.65.

| Attempt | Entry | Hold INR | Spend INR | Why |
|---|---|---|---|---|
| 1 | `reserved` | +0.65 | 0 | |
| 1 | `released` | −0.65 | 0 | The provider returned a 500 |
| 2 | `reserved` | +0.65 | 0 | Fallback |
| 2 | `settled` | −0.65 | 0.15 | 1,200 in, 1,000 of them cached, and 300 out: 200 × 1 + 1,000 × 0.10 + 300 × 4 = 1,500 millionths |
| 3 | `reserved` | +0.65 | 0 | A later request |
| 3 | `pending` | 0 | 0 | The client left mid-stream |
| 3 | `estimated` | −0.65 | 0.65 | Nothing heard for 15 minutes |

Totals: INR 0.80 spent, nothing reserved, INR 9.20 left.

## Semantic cache

A simple question that was already answered gets the same answer again, even when it is worded differently. That costs nothing and calls no provider. The cache would rather miss than be wrong: a miss costs one normal call.

**Order.** Key, requests a minute, redaction and blocked topics come first, then the cache. So a hit still counts as a request and never gets around a policy. The monthly budget is not checked, because a hit spends nothing.

Every reply says what happened in `X-Tomato-Cache`:

| Value | Meaning |
|---|---|
| `hit; similarity=0.935` | Answered from the cache. `usage` is zero, ids are new, and there is no ledger entry |
| `miss; reason=no_match` | Nothing similar enough is stored |
| `miss; reason=negation; similarity=0.956` | Something similar is stored, but it asks something else. Also `numbers`, `names` and `wording` |
| `bypass; reason=tools` | This request never uses the cache |

The hit rate is hits / (hits + misses). Bypasses are counted apart, by reason. Counts reach the database every 5 seconds, so a crash can lose the last few.

### Which requests may use it

Only a single English question that starts like one ("what", "how", "why", "explain"), has at most 400 characters and one sentence. These always bypass it:

- tools, JSON output, earlier turns, a temperature above 0, chaos tests, and `Cache-Control: no-cache` or `no-store`
- anything redacted, and questions about "my", "this", "that" or "it". A "that" which only joins a clause is allowed, in one shape: "What is the gas that plants absorb?"
- refunds, orders, payments and accounts
- live facts such as prices, weather, office holders and records
- health treatment, law, money advice, safety, and opinions

Leaving `temperature` out does not count as asking for variety.

### When two questions are the same

1. **Same scope.** Team, chosen model, fixture or real mode, route settings, blocked topics, system instructions, generation settings, `Accept-Language`, encoder revision and rules version must be identical. The prompt version counts as well, so a promotion never returns an answer to the old text. Each scope is searched on its own.
2. **Similar meaning.** A small encoder on the gateway's own CPU turns the question into 384 numbers, and pgvector finds the five closest. They must reach the team's threshold.
3. **Same question.** Both are rewritten into plain words, where common phrasings become equal: "What does X mean?" and "Explain X." Then numbers, negation, names and the remaining words must match in the same order. Any difference the rules cannot explain is a miss.

Step 3 is needed because similar is not the same. "Convert kilometres to miles" and "convert miles to kilometres" score 0.998, while the true pair "What is the boiling point of water?" and "At what temperature does water boil?" scores 0.841.

### Measurements

`tests/data/cache_pairs.json` holds 110 hand-written pairs: 45 that share an answer and 65 traps. The rules were tuned on the first set. The second was scored for the first time after that. One later fix, which only made the rules stricter, did not change either result.

| | Tuning set | Held-out set |
|---|---|---|
| False hits with similarity 0.85 alone | 14 of 35 | 14 of 30 |
| False hits with the word rules, at any threshold | 0 of 35 | 0 of 30 |
| Paraphrases found with the rules, at 0.80 | 23 of 25 | 18 of 20 |
| **At 0.85, the default** | **21 of 25** | **16 of 20** |
| At 0.95 | 6 of 25 | 6 of 20 |

We then searched for pairs that fool the rules, such as "What is a hop?" and "What is a hoping?". The worst scored 0.74, so 0.85 leaves a margin.

Rules version 2 (24 December 2026) allows the joining "that". The table was measured again and did not change; the labelled pairs hold no such question. A separate probe compared 133 generated questions, "What is the X that Y?", in all 8,778 pairs. The first draft matched 7 pairs that differ only in tense ("orbits", "orbited"), so words after "that" are now compared exactly as written, and none match. Paraphrases inside that clause are therefore misses.

The set is small and written by the same author as the rules, so real traffic will differ.

**Speed**, on this machine with embedded PostgreSQL: encoding takes 8 ms (median), and an exact search takes 1.6 ms with 100 answers in a scope, 2.5 ms with 1,000 and 10 ms with 10,000. That is fast enough without an approximate index, which would also miss some matches.

### What is stored, and for how long

- The question, its answer and the vector, per team. Nothing that needed redaction is stored, on either side.
- Only complete answers from the chosen model. Never errors, cut-off or refused answers, broken streams or a fallback's answer.
- For the team's lifetime setting, 1 hour by default. Shortening it applies at once. Each team keeps its newest 10,000 answers.
- Questions that miss at the same moment each call the provider, and one answer is kept.

### If something breaks

The encoder loads after the gateway starts, and requests bypass the cache until it is ready. A lookup may take 250 ms (`TOMATO_CACHE_TIMEOUT_SECONDS`), then the request goes to a model. Two threads (`TOMATO_CACHE_ENCODER_THREADS`) bound the CPU it uses. A missing encoder or a failing database turns the cache off, not the gateway.

The encoder is `all-MiniLM-L6-v2` (Apache 2.0), pinned to one revision and checked by SHA-256. `scripts/setup.ps1`, CI and the image build download it. Serving never does.

## Traces and figures

One trace is made for every `POST /v1/chat/completions`, whatever happens to it: an answer, a refusal, a cache hit, a crash, a broken stream or a client that leaves. Its ID is the `X-Request-Id` of the response.

A trace holds the team, key prefix, routing decision, every attempt, normalised error code, tokens, rupees, billing state, cache result, repair, fallback, first-token time and total time. It never holds messages, answers, unknown model names or keys. `prompt_version` is a name such as `refund-classifier@2`, never the text.

An agent can send `X-Tomato-Agent-Run` (a UUID) and `X-Tomato-Agent-Step` (0 to 999) to link its requests. Anything else in those headers is ignored, so free text cannot get into a trace.

### How a trace travels

1. When the response has ended, the gateway puts the trace in a memory buffer with `put_nowait`. This never waits. It took about 27 microseconds here (median).
2. A background task sends batches to the Redis Stream `tomato:traces`.
3. The trace worker reads them in a consumer group, inserts them into `request_traces`, commits, and only then acknowledges and removes them from the stream.

An entry can arrive twice, but `request_id` is unique, so it is stored once. If a worker dies, another takes over its entries after 60 seconds. An entry that cannot be read, that PostgreSQL refuses, or that was handed out more than five times goes to `tomato:traces:quarantine`, which keeps the latest 1,000. A database outage is never blamed on an entry: the worker waits.

Traces are deleted after 30 days (`TOMATO_TRACE_RETENTION_DAYS`).

### What can be lost

Billing does not depend on traces. The ledger is written separately, so a lost trace never changes spending.

| Event | Lost traces | Counted? |
|---|---|---|
| Redis or the stream is unavailable | None, until the gateway's buffer is full: 5,000 plus one batch of 100. Then new ones are dropped. | Yes, `dropped` |
| The worker is down | None, until the stream holds about 20,000. Then gateways hold traces back as above. | Yes, `dropped` |
| A gateway crashes | What is in its buffer. Normally a few milliseconds of traffic, but the whole buffer during an outage. Also requests still in progress. | No |
| Redis crashes | Up to about a second of entries, with the append-only file that Compose turns on | No |
| The worker crashes | None. They are delivered again. | - |
| More than 5 requests a second with an invalid key, per gateway | The rest of those refusals, so that strangers cannot push out real traces | Yes, `unknown_callers_skipped` |

### Telling outages apart

`GET /traces/health` names each problem separately:

- `trace_transport_unavailable`: a gateway cannot add to the stream, or the stream is full. Answers, limits and billing are unaffected.
- `rate_limit_store_unavailable`: a gateway is counting requests per minute by itself, so limits are looser. Traces of those requests have `shared_rate_limit: false`.
- `no_worker_running`, `trace_database_unavailable` and `worker_lagging` (oldest entry over a minute old): traces arrive late.
- `no_gateway_reporting`: no gateway has reported for 15 seconds.

Both of the first two use the same Redis, so a complete Redis outage causes both. The endpoint then answers `unavailable`, and details are in the gateway logs.

### What the figures mean

All of them take `from`, `to` (24 hours by default, 92 days at most) and `team_id`. Only traces from the current provider mode count, so fixture results never mix with real ones.

- **Error rate** is failed / (ok + failed). Failed means a 5xx or a stream that broke. Refusals (4xx) and cancelled requests are in neither number. The response states this too.
- **Latency** covers requests that ended ok, from arrival to last byte. `uncached_total_ms` leaves out cache hits. First-token time covers streams only.
- **Cache hit rate** is hits / (hits + misses).
- **Provider health** counts calls, not requests, and leaves out injected chaos. `breaker: open` means it opened and no call has succeeded since.
- **Spend by team** adds up the ledger by the time of each charge. `estimated_inr` is the part no provider confirmed.

A trace shows money as it was when the request ended. Its detail also lists the ledger lines, which may have moved on, for example from pending to estimated.

## Prompts

A team owns its prompts. A version holds messages and typed variables, and cannot be changed: a database trigger refuses it. The prompt points at one active version.

A template can only say `{{name}}`. There are no expressions, so filling in a prompt cannot run code. Values are inserted once and are not read as templates themselves. Every placeholder needs a declared variable, and every variable must be used. A variable is a string, integer, number or boolean, and may have a default, a maximum length or a list of choices. Error messages name variables, never values.

### Using one

A request adds one optional field, `tomato`. Without it, nothing changes for OpenAI SDK users.

```python
from shared.prompts import use_prompt

client.chat.completions.create(
    model="auto", messages=[], **use_prompt("refund-classifier", {"request": text, "order_total_inr": 900})
)
```

| Field | Meaning |
|---|---|
| `prompt` | Name in this team's registry |
| `version` | A fixed version. Without it, the active one |
| `variables` | Values to fill in |
| `strict_model` | Only the requested model may answer, or the request fails. Works without a prompt too |

The caller's `messages` follow the prompt's own, and may be empty if a prompt is named. The response header `X-Tomato-Prompt` says which version was used.

The gateway fills the prompt in before the guardrails run, so personal details in a variable are redacted like any other text. It decides the version once. Retries, fallbacks and JSON repairs keep it.

### Promotion

Promoting locks the prompt, checks that the active version is still the one the caller saw, moves the pointer, and writes the release and the audit entry in the same transaction. Of several simultaneous promotions one succeeds and the others get 409. A PostgreSQL notification then clears each gateway's copy. If the notification is lost, copies expire after 10 seconds.

A rollback undoes the latest promotion that has not been undone yet. Rolling back twice goes back two promotions, instead of switching between the same two versions.

## Evals

A run answers every case of one dataset version with each chosen prompt version on each chosen model.

- **Same path as real traffic.** The eval worker calls `/v1/chat/completions` on the gateway. It has no provider keys.
- **Own identity.** Each run gets a temporary team, limited to the run's budget and models, with the owner's blocked topics and the cache off. Its key exists only in the worker's memory, and is revoked when the run ends.
- **No stand-ins.** Requests use `strict_model`. The worker also checks the model, prompt version, provider mode and cache header of each reply. An answer from anything else is a failed case.
- **Fixed scoring.** A reply counts only if it is exactly one label, ignoring capitals, spaces, quotes and a full stop. No model judges another.
- **Honest totals.** Accuracy is correct cases out of all cases, so a failed case counts as wrong. Coverage shows how many were answered. Accuracy stays empty until the run has finished. Latency covers answered cases, and is measured by the worker, so it includes the gateway.
- **Costs from the ledger**, including failed tries. The run's total also includes calls whose reply was lost in a crash.

### If a worker stops

PostgreSQL is the queue. A worker holds a run by a lease of 60 seconds, which it renews every 2 seconds. A worker that shuts down gives its run back. After a crash the lease runs out and another worker continues with the cases that have no result. Each case is stored once, and a worker that lost its lease can store nothing. A call that was in progress during a crash may be made, and paid for, twice. After five interrupted starts a run is marked as failed.

### Fixture and real runs

Starting a run must name the platform's provider mode, so nobody starts paid calls by mistake. Real runs also need a budget. If the platform's mode changes while a run waits, the run fails instead of continuing. Every run, export and file name says `fixture` or `real`. Fixture answers are picked by a hash of the request, so fixture scores mean nothing.

The estimate is an upper bound: one token for each byte of input, and the longest allowed output. A budget below it is allowed. Cases that no longer fit then fail with `budget_exceeded`.

## Refund agent

A reference app that uses the platform like any other client. It holds one team key, for the gateway, and the OpenAI SDK points only there. It refuses to start if it finds a provider key or a provider's address, and in Compose its networks have no route to the internet. Customers, orders and refunds are invented. No money moves.

### What the model may do

| Tool | Effect |
|---|---|
| `lookup_order` | Shows one order of the signed-in customer |
| `check_refund_eligibility` | Returns the policy's decision |
| `issue_refund` | Prepares a refund. Offered only after an order was found eligible in this conversation |
| `escalate_to_person` | Records that a person should take over |

The model only suggests. `shared/refunds.py` decides from stored facts, and `apps/refund_agent/store.py` enforces it:

- The customer comes from the token, never from the model. Someone else's order looks exactly like one that does not exist.
- The amount is the order's price. The tools have no field for an amount, and unknown fields are refused.
- Orders can be refunded for 30 days after delivery. Unwanted items must be unused and not on final sale. Above INR 10,000 for an order, or INR 20,000 for a customer in 30 days, a person decides.
- The reason and whether an item was used are the customer's own claims, as the model understood them. They can make a refund possible, but never beyond the limits above.
- Order notes go to the model marked as untrusted. The tests use a model that obeys a hostile note completely, and it still gets nothing.

### Confirming

Only `POST .../proposals/{id}/confirm`, sent with the customer's own token and the amount they saw, issues a refund. Writing "yes" in the chat does not. All rules are checked again at that moment. The offer lasts 30 minutes.

The proposal's id is the idempotency key. `refunds` has a unique constraint on it and another on the order, and it refuses updates and deletes. Confirming again returns the first refund with `already_confirmed: true`. Every transaction about refunds locks the customer first, so two confirmations at once cannot pass the customer's limit together.

### Conversations

| Endpoint, all under `/api/refunds` | Purpose |
|---|---|
| `GET /orders` | The customer's orders |
| `POST /conversations`, `GET /conversations/{id}` | Start one, or read its messages, open proposal and timeline |
| `POST /conversations/{id}/messages` | Send `{"text": ...}`. Answers when the turn is done |
| `POST .../proposals/{id}/confirm`, `/decline` | The customer's decision |
| `POST /session`, `GET /session`, `DELETE /session` | Sign the customer page in, ask who is signed in, sign out. See below |

### The customer page

`/shop` in the web app is the customer's side: their orders, the conversation, and the confirm and decline buttons. It never shows the timeline, request IDs or spending, which stay in the console.

- **Sign-in.** `POST /api/refunds/session` with the customer's token puts it in an HttpOnly, `SameSite=Strict` cookie on `/api/refunds`, so no script can read it. The cookie ends when the customer does, and it is `Secure` behind HTTPS.
- **Changes.** With the cookie, any change also needs the `X-Tomato-Shop` header. Another site cannot add that header, because the API never grants CORS. A bearer token still works without the header, as before.
- **Signing out** forgets the cookie in that browser. The token stays valid until it expires.
- **Getting there.** A real shop would have its own sign-in. Here, the console's Refunds page signs the same browser in when it makes a demo customer, then links to `/shop`, so the token is never shown or copied. Anyone else can paste a token as the sign-in code.

- A turn has at most 6 model calls, 4 tool calls per reply and 120 seconds. At the call limit a person is asked. A conversation has at most 20 turns.
- Only one turn runs at a time. It is saved as a whole, so the history never holds half a tool exchange. After a failure the customer can send the same message again.
- Messages are redacted before they are stored or sent.
- The timeline holds tool names, outcome codes, order numbers and gateway request ids. It holds no text or arguments. The conversation's id is the agent run id in the traces, so `GET /api/admin/traces?agent_run_id=` finds every call.
- The agent's team has the cache switched off, and requests with tools bypass it anyway.
- The prompt is `refund-agent` in the agent's own team. A new version can be promoted without a restart.

`TOMATO_REFUND_MODEL` chooses a model, and `auto` follows the team's route. With fixture providers the stand-in goes through the tools by matching text. That tests the rules and the plumbing, not a model's judgement.

### The client dashboard

`/client` in the web app is for a team that calls the gateway. It shows only that team's own figures, and lets the team manage its own keys and settings: the month's budget, spent, held and left; requests, error rate, answer times and cache hits for the last 24 hours, 7 days or 30 days; spending by day and by model; recent requests; and the prefixes of the team's keys. It never shows other teams, prompts, traces' routing detail or any platform setting.

- **Sign-in.** The team pastes one of its API keys into `POST /api/client/session`. The key is checked once and not kept. The browser gets a random token in an HttpOnly, `SameSite=Strict` cookie on `/api/client`, stored in `client_sessions` only as a SHA-256 hash, for 12 hours. Shadow, evaluator and eval-run teams cannot sign in.
- **Scoped.** Every route under `/api/client` acts on the session's team only. Every change, and signing in and out, needs the `X-Tomato-Client` header, which another site cannot add.
- **What a client can change.** Its keys (create, replace with an overlap, revoke), its route strategy, allowed models and blocked topics, its cache settings, and clearing its cache. Activating, renaming, prompts, experiments, shadow traffic and evals stay with administrators. Changes go through the console's own functions in `apps/control/teams.py`, so the `tomato_config` trigger tells the gateways at once, and the audit trail names the actor `client <key prefix>`.
- **Limits only go down.** Budget, token cap and requests a minute can be lowered from the dashboard, and raised again up to what an administrator set, never above. Those values are kept in `team_limits` (migration 0013) the first time a client changes a limit; an administrator's later change to a limit updates them. A team without a row has never had a limit changed by its client. If the previous release is rolled back to and an administrator lowers a limit there, the kept value is not updated, so a client could raise the limit back to the earlier administrator value until an administrator changes it again under this release.
- **Ending.** A session stops working at once when its key is revoked (or its rotation overlap ends), when the team is deactivated, at signing out, or after 12 hours. Each request checks all of these in the database.
- **Figures.** Request figures are the console's own report queries, run with the session's team as the filter, so both pages always agree. Spending comes from the ledger, in the billing time zone. Traces hold no message text, so neither does the dashboard.
- **Keys** are listed by prefix only. A new key is shown once. Revoking the key a session signed in with ends that session.
- **Getting there.** The console's Teams page has **Open the client page** beside a team's keys, and the box that shows a new key says the team can sign in there with it. The console never signs a browser in as a team: someone has to paste the key. Any of a team's active keys signs in with the same rights.

## Operations console

A Next.js app at `/`. The pages are static files without any data. Everything they show is read from the public API by the browser, through the same proxy as other callers. `/status` needs no sign-in.

### Signing in

1. The browser sends the admin token once, to `POST /api/admin/session`.
2. The control API answers with a random session in a cookie. Page scripts cannot read it, it goes only to `/api/admin`, and other sites cannot make the browser send it. It ends after 8 hours, at sign-out, or when the admin token is changed. PostgreSQL keeps only its hash.
3. Every change also needs the `X-Tomato-Console` header, which another site cannot add. A wrong bearer token is refused even beside a good cookie.

A session can be read-only. The API enforces that, and the buttons only reflect it. The audit trail shows the name that was typed at sign-in, marked `(console)`. It is not verified, because everyone shares one token.

New team keys and demo customers' tokens are kept in the page's memory only. Nothing is written to browser storage.

### Types

`scripts\api-types.ps1` describes the control and refund APIs and generates TypeScript types from them. A Python test and the web check fail if the committed files are out of date.

### Who moves what

Each animated element belongs to one library.

| Library | Used for |
|---|---|
| Framer Motion | Drawers and boxes, the total that counts up, and the markers that slide in the menu and the client page's period buttons |
| GSAP | Growing the tomatoes once, and replaying the attempts of one request, when asked |
| React Three Fiber | The tomatoes at the sign-in, on the overview and on the client page, and the provider picture |

With reduced motion, nothing moves by itself. The counting figure is adapted from React Bits and the water drops at the sign-in from ThreeUI. See `web-tomato/THIRD_PARTY_LICENSES.md`.

### The design

The pages share one design, Glasshouse, described in [superpowers/specs/2026-12-25-glasshouse-design.md](superpowers/specs/2026-12-25-glasshouse-design.md). Colours are variables in `app/globals.scss`, once for day and once for night, and the device setting picks one. Shared shapes are mixins in `styles/_kit.scss`. `components/glass.tsx` turns every section inside it into a pane.

**When 3D code is fetched** (changed on 25 December 2026). It used to be fetched only after a click. Now `components/vine.tsx` also fetches it for the tomatoes, after the page has loaded and the browser is idle, and on the overview only once the figures are in. A browser test holds the 3D code back and checks that the figures still appear. The provider picture still waits for a click. The tomatoes are hidden from screen readers, because the page says the same in text, and without WebGL they are left out. A tomato is drawn only while something moves.

### States

Each block loads, fails and recovers alone. If a later read fails, the last figures stay, faded, with the time they are from. A hidden tab stops asking until it is seen again. The team, the period and the open request are in the address, so a view can be shared.

## Spend alerts

A team chooses up to three shares of its monthly budget (80% and 100% are suggested) and one https webhook on its client page. The design is in [superpowers/specs/2026-12-24-spend-alerts-design.md](superpowers/specs/2026-12-24-spend-alerts-design.md).

- **Finding a crossing.** Every 15 seconds (`TOMATO_ALERT_CHECK_SECONDS`) the trace worker compares each team's settled spending in `spend_accounts` with its budget and inserts one row per threshold reached, with `ON CONFLICT DO NOTHING` on a partial unique index over team, month and threshold. That index, not a lock, is what makes an alert fire once a month however many workers or requests race. Held amounts do not count: an alert reports money spent.
- **Refused before reaching 100%.** The ledger refuses a request whose worst-case hold does not fit, so settled spending can stop short of 100%. When the gateway refuses a team for its budget it sets `tomato:budget_refused:<team>:<month>` in Redis (40-day expiry), and the check treats that as reaching every threshold.
- **Sending.** A worker takes due rows with `FOR UPDATE SKIP LOCKED` and a 60-second lease, and posts compact JSON: the type, alert ID, team ID and name, threshold, spent and budget in rupees, the month and the time. No message text, key, model output or request ID. Each post carries `X-Tomato-Alert-Id`, `X-Tomato-Timestamp` and `X-Tomato-Signature` (`sha256=` HMAC of the timestamp, a dot and the body, with the team's secret). Failures retry after 30 s, 2, 10 and 30 minutes, then hourly, and give up after 24 hours.
- **Addresses.** `shared/webhooks.py` resolves the host and refuses it unless every address is public, then connects to that checked address, with the original name for TLS, so a second lookup cannot point elsewhere. No redirects, no proxy settings from the environment, a 5-second limit and at most 4 KB read back. Private addresses are allowed only with `TOMATO_ENV=local`, for the demo and browser test; `TOMATO_WEBHOOK_ALLOW_PRIVATE=true` is refused in a deployed environment.
- **Who controls what.** The team's dashboard saves thresholds and the address, replaces the secret (shown once) and queues a test. An administrator sees each team's alerts on the overview's budget list and can switch them off; a switched-off team's queued alerts are marked failed, not sent. Every change is in the audit log, with the address's host only.

Measured on the native stack with fixture providers (synthetic, `scripts\alerts-demo.ps1`): see docs/progress.md.

## Speed and outages

[README](../README.md#speed) has the measured numbers and the commands. These are the findings.

### What limits one gateway

Profiled with 50 open streams, in the order the problems were found:

1. **Ledger round trips.** Each reservation and settlement was a transaction of five or six statements. Each waited its turn on a busy event loop while the team's row stayed locked, and SQLAlchemy spent much of the CPU building them. They are now one call each. First event overhead at p95 went from 356 to 381 ms down to 36 to 42 ms, and the gateway's CPU from about 0.8 to about 0.3 cores.
2. **Opening database connections.** SQLAlchemy's default keeps 5 connections and closes the next 10 after every use. A burst opened hundreds of connections. Keeping the same 15 open (`TOMATO_DATABASE_CONNECTIONS`) took burst p95 from 270 to about 150 ms. The most connections a gateway can hold did not change.
3. **A statistic before the first event.** Recording the time to first token in Redis used to delay that first event. It is now recorded in the background.
4. **A new provider connection for every call.** The adapter stopped reading at `[DONE]`, a few bytes before the end of the body, and httpx closes a connection whose response was not read to the end. Every call therefore opened a new connection; against a real provider that is a new TLS session too. The adapter now reads on to the end, for at most a second. Twenty calls in a row used 20 connections before and 1 after. Found when this laptop ran out of local ports.
5. **One large connection pool.** Reusing connections first made bursts slower: p95 302 to 308 ms against 259 to 264 without reuse, in alternating runs. httpcore 1.0 walks every connection in a pool, with a system call for each idle one, whenever a request starts or ends. A burst of 150 requests made 105,848 such checks and spent 765 ms on the pool's bookkeeping. Each provider now has 8 pools of 25 connections, used in turn (`apps/gateway/providers/pool.py`). The bookkeeping fell to 259 ms, and in alternating runs bursts measured 208 to 212 ms against 293 to 396 ms without reuse.

What is left is the CPU of one process. A gateway is one Python process on one core. At 100 open streams it used 0.82 cores and first event overhead reached 360 ms at p95. At 200 it used 0.84 to 0.88 cores, p95 was 1.9 to 2.2 s, and 7, 8 and 86 requests in three runs got a 503 because the budget check timed out. Four gateways at 200 streams used 2.55 cores together, with no errors and a p95 of 222 ms. The first bottleneck is therefore CPU in the gateway process, and the cure is more processes.

### Ten times the load

Ten times 50 is 500 open streams. **This is a hypothesis, not a measurement:** the load generator, provider and database all share one laptop, so 500 streams here would measure the laptop.

- CPU: four gateways handled 200 streams with 2.55 cores. That suggests about 20 gateway processes, on 6 to 8 cores, for 500 streams at a p95 under 50 ms.
- PostgreSQL: each request makes two short function calls. At 500 streams of 1.3 seconds that is about 770 calls a second, which a single PostgreSQL usually handles. 20 gateways with 15 connections each need 300 connections, more than the default 100, so a pooler such as PgBouncer in transaction mode would be needed. Configuration notifications need a session connection, so the listener would bypass the pooler.
- One team's row: every reservation for one team updates the same row. Measured on 22 December with 50 streams on one team: the team's lane wait reached 119 ms at p95 while pool waits stayed near zero, so the lane confines the queue to that team. At 500 streams for one team this row is the most likely next limit for that team.
- Database pool and encoder: with the cache on and mostly hits, one gateway served 93 requests a second, pool waits reached 219 ms at p95, and 12.6% of cache lookups gave up waiting for the encoder threads. Figures and method: [walkthrough](walkthrough.md#4-what-breaks-first-at-10).
- The evaluator pool row is shared by all evaluator teams, so it has the same limit.

### Drills

`scripts\drills.ps1`, last run 22 December after the restart, before Groq replaced OpenAI, so the synthetic provider stood in for OpenAI. It does not depend on the real provider. With the synthetic provider, real gateway, trace worker and PostgreSQL, fake Redis, and 10 to 30 clients:

| Drill | What callers saw | Notes |
|---|---|---|
| OpenAI answers nothing for 30 s | All answered, by Gemini. First event p95 1.17 s while the breaker opened, then normal | 10 of 50 requests still tried OpenAI before its breaker opened. OpenAI was used again once the breaker's 3 s pause had passed |
| OpenAI answers 429 | All answered, by Gemini, p95 208 ms | 5 of 50 requests tried OpenAI first |
| Trace worker stopped for 100 requests | All answered, p95 203 ms | 100 traces waited in Redis. Once restarted, the worker stored every one in 4.9 s. One had been handed to the stopped worker, and was taken back after the idle time |
| One team's budget row locked | That team waited about 1 s, then was answered. Other teams were unaffected, p95 127 ms | Before the per-team share of connections, the locked team took all 15, and other teams got 503s |

The waits in drills are shortened: idle timeout 1 s, breaker open 3 s, trace takeover 5 s. The defaults are 60 s, 30 s and 60 s.

## Decisions

| Decision | Reason | Cost |
|---|---|---|
| Shadow traffic (Phase 13 D, 22 December 2026) | The copy is offered after the answer, with `put_nowait` on a bounded in-memory queue, so production never waits and no text is written anywhere. The separate limit is a hidden `shadow` team billed through the existing ledger functions, so reservations, settlement and reconciliation need no new code. Quality is the cache encoder's similarity plus automatic checks, so it costs no extra model call. The breaker is read-only for shadow calls | Copies are lost on restart, and each gateway samples on its own. The worker shares the gateway's CPU: about 2 to 4 ms on production p50 in the local demo with every request copied. The previous release cannot open a shadow team by its ID. Requests with tools are never compared |
| A/B experiments on prompt versions (Phase 13 C, 22 December 2026) | Prompt versions are already immutable and released through the registry, so a variant is a version and a rollback returns to the active one. Assignment is a salted hash, so it needs no lookup table, keeps a unit in one variant and never stores the session. Caller feedback carries only an outcome and a score, and is accepted only for the team's own assigned requests | Exposures depend on traces, which can be lost in an outage. Variants cannot change model or settings. Rollback is manual, and there is no console screen yet |
| A read-only MCP server for metrics (Phase 13 B, 22 December 2026) | Operators can ask an assistant about spend and latency without being given the admin token. It runs as a stdio process that only calls the control API's metric routes with a separate reader token, so no new database role, SQL path or content path exists | A second token to manage. Day boundaries are decided in `apps/metrics_mcp/periods.py`, so the console and the MCP answers agree only when the console asks for the same instants. The SDK (mcp 2.4.0) is days old |
| Groq instead of OpenAI as the second provider (22 December 2026) | The user's choice. Groq hosts OpenAI's open-weight gpt-oss models behind an OpenAI-compatible API | `/api/eval/providers` lists `["groq","gemini"]` and chaos takes `fail-provider=groq`. The spec's example lists `openai`, so an evaluator expecting that name will see a difference. Teams limited to the old model names must be given new ones |
| One Python project and one image, five entrypoints | One lockfile and no version skew between services | Every image carries all dependencies |
| `/api/health` sits outside `/api/admin/*` | The status page and smoke tests need it without a session | One extra public route |
| Workers serve HTTP health probes on the internal network | All five processes are probed the same way | An unused port per worker |
| Caddy as the public proxy | Per-route flushing for SSE, and simple TLS in Phase 12 | None noted yet |
| Provider keys are passed only to the gateway | The refund app and workers cannot call a provider directly | None |
| Fixture mode is refused in evaluator and production | A deployment can never serve fake answers | Deploying needs both keys |
| Evaluator hooks are refused in production | Hooks create keys without an admin session | A separate evaluator deployment |
| PostgreSQL notifications for cache clearing, not Redis | Sent only if the change commits, so there is no second write to lose | One extra connection per gateway; needs session pooling if a pooler is added |
| Plain SHA-256 for keys | Keys are random, so slow hashing adds cost and no safety | None |
| Gemini through its OpenAI-compatible endpoint | One shared parser for both providers | Gemini-only features are out of reach |
| Plain HTTP adapters, not the providers' SDKs | Full control of cancellation, retries and logging | We track API changes ourselves |
| Plain ASGI code for response headers | Function middleware hides client disconnects from streams | None |
| Fail over first, wait only when nothing is left | The client gets an answer sooner | A brief blip moves a request off its preferred model |
| Breaker logic in Redis scripts, on Redis's clock | Counting and leasing are atomic across gateways | Tests need a Lua-capable fake |
| Breakers fail open without Redis | An outage of a helper must not stop requests | No protection during that time |
| Placeholders are not swapped back in replies | The gateway keeps no personal data, even in memory | Clients see `[EMAIL_1]` in answers that quote it |
| Our own patterns for redaction | Few dependencies, and Indian formats need care anyway | We maintain them. The tests are the specification |
| A word list for topics, not a model | Fast, predictable and explainable | Misses unusual paraphrases. The cache's encoder could add a second check |
| Charge the full hold when usage is unknown | A budget can never be exceeded unnoticed | A client that often disconnects pays too much |
| A default output limit of 8,192 tokens | Without one, each call would reserve up to 128,000 | Long replies need an explicit `max_tokens` |
| Ledger steps as PostgreSQL functions | One round trip, so a team's row is locked only while PostgreSQL works | Two functions to change in migrations, outside the Python code |
| Eight small connection pools per provider | httpcore's bookkeeping grows with the square of a pool's size | Up to 64 idle connections per provider instead of 50 |
| A third of the database connections per team | A stuck row stops one team, not all | One team alone gets less of the database |
| Running totals beside the ledger | A reservation is one guarded row update, not a sum over history | Two places to keep equal, in one transaction |
| Budgets fail closed, rate limits fall back to local counting | Money needs certainty; a rate limit only needs to be close | A database outage stops chat requests |
| Word rules after the vector search | No threshold separates "enable" from "disable" | Many true paraphrases are missed, and only English works |
| Exact vector search | 10 ms at the largest size a team can have | Must be measured again if the share per team grows |
| Zero `usage` on a hit | Adding up `usage` matches the ledger | Clients cannot see the original answer's size |
| No waiting for an identical question already in progress | One slow call cannot hold up others | Several equal questions at once are each paid for |
| Gateways stop at a stream limit, instead of letting Redis trim | Every dropped trace is counted | A long worker outage loses the newest traces, not the oldest |
| Traces are recorded by one ASGI layer | Refusals, crashes and stream ends cannot be forgotten in some branch | None |
| Percentiles are computed from stored rows | Exact, and any filter works | Will need summary tables at high volume |
| `tomato` as a body field, not a header | Variables can be long, and SDKs support extra body fields | OpenAI itself would refuse the field, so such calls work only here |
| Our own `{{name}}` templates, not Jinja | Nothing to sandbox | No loops or conditions |
| Prompts that write the user's message skip the cache | Two filled-in templates look alike even when their values differ | Repeated classifications are paid for each time |
| PostgreSQL as the eval queue | The run and its results commit together, and nothing else has to be kept in step | Workers poll every 2 seconds |
| A temporary team per run | The normal budget and key checks apply, and spending is easy to find | One more team row per run |
| The agent's key is made before the platform starts | Compose and native runs need no manual step | The key is in `.env`, like the other local secrets |
| Confirmation is an API call by the customer, not a tool | A model that is wrong or tricked cannot spend anything | One more click |
| Conversation history in one JSON column | A turn is saved in one step | Rows grow, up to the turn limit |
| One admin token, exchanged for a session | Page scripts never hold a lasting credential, and no user accounts are needed | Names in the audit trail are not verified |
| The browser calls the public API, with no server between | One API to secure and test | Pages show nothing until scripts run |
| Our own SVG chart | One chart does not justify a library | We maintain its keyboard and table views |
| One route policy per team, stored on the team | The contract says "the team's current route policy" | A second named route would need a new table |
| Readiness accepts a schema newer than the build | Old instances stay up during a rolling deploy | Migrations must be backward compatible |
| Native mode uses embedded PostgreSQL and fakeredis | The build machine has no Docker | Real Redis is only exercised in CI and Compose |
| Services connect as `tomato_app`, migrations as the owner | A service bug or leaked connection string cannot change the schema or rewrite the ledger | Rights must be granted again when tables are added: `shared.migrate` does it on every release |
| Secrets as files, read through `NAME_FILE` | Nothing secret in environment variables, Compose files or `docker inspect` | A local `.env` is turned into files on each `compose.ps1` run |
| Production and evaluator as separate deployments on separate servers | The hooks must never exist in production, and both need ports 80 and 443 | Two servers, two sets of keys |
| One routes file for the local and TLS proxies | The routes cannot drift apart | Caddy `import` in both files |
| Images tagged with the commit, rollback without building | A rollback cannot pick up other code | Old images must stay on the server |

## Limitations today

- A demo customer's token stands in for a shop's sign-in. Only an administrator can create one.
- Requests for a person are only stored. Nobody is notified, and no screen lists them yet.
- The refund agent has no streaming. A turn answers when it is complete.
- An eval run's spending does not count against the owning team's monthly budget. It has its own budget instead.
- A run that crosses midnight on the 1st of a month gets its budget again, because budgets are monthly.
- An eval worker carries out one run at a time, with four cases at once. Start more workers for more runs.

- A call with unknown usage is charged its full reservation, which is usually too much. There is no way yet to correct one by hand.
- The exchange rate and prices are edited by hand in the catalogue. Nothing checks them against a provider's invoice.
- Expired evaluator teams are retired only when `apps.control.cleanup` runs, daily from cron in a deployment. Their rows stay, on purpose.
- `X-Tomato-Service` response headers reveal which process answered. Smoke tests use this to prove routing.
- The database owner is also PostgreSQL's superuser in the official image. Only `migrate` and `backup` use it.
- The only deployment is the Vercel demo. The two-server deployment has not been carried out.
- Image tags are pinned by version, not by digest.
- A wrong cache hit is still possible when two questions differ in a way the rules do not know. Shorten the lifetime, raise the threshold, or clear the team's cache.
- The summary, series and provider figures read every trace in the range. With a million traces in a day they take 1 to 4 seconds; up to 100,000 they stay under a quarter of a second. Summary tables would be needed above that.
- One gateway process uses one CPU core. With 50 requests arriving at the same instant the overhead p95 is over 80 ms even with four gateways. Run more gateway processes than a rolling load needs.
- The encoder and the word rules know English only. Questions in other languages always go to a model.
