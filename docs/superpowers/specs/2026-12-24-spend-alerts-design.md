# Spend alerts (Phase 13 extension E): design

Approved by the user on 24 December 2026 ("Sounds right, run with it"). TOMATO_BUILD.md lists extensions A to D only; the user chose spend alerts as E.

## Intent

A team hears when its spending crosses a share of its monthly budget, such as 80%, before requests start being refused at 100%, without anyone watching a dashboard. Each threshold is sent to the team's webhook at most once a month and shows on the client page and the console.

## Goals

- A team sets up to three thresholds, in whole percent from 1 to 100 (default 80 and 100), and one webhook address, on its client page.
- Saving the first address gives a signing secret, shown once, like a new key. It can be replaced.
- "Send a test alert" delivers a test that the team can see arrive.
- Each threshold fires at most once per team per billing month (Asia/Kolkata), enforced by a unique index.
- Failed deliveries are retried with back-off for 24 hours. Each alert's state shows on the client page and the console.
- An administrator sees every team's alert setup and recent alerts on the console's Budgets page, and can switch a team's alerts off or on.
- Measured: time from crossing to delivery, and exactly one alert and one delivery when many requests settle at once.

## Non-goals

- Email, SMS or chat integrations. Only a webhook.
- Alerts on tokens, request rate or the evaluator pool.
- Changing what the gateway does at 100%. Alerts only tell.

## Anti-goals

- No alert check on the gateway's request path.
- No request to a private, loopback, link-local or otherwise non-public address, including Tomato's own containers. A team must not be able to use the webhook to reach inside the deployment.
- No prompt, reply, key, request ID or model name in an alert, a log line or a trace. The signing secret is never logged and never returned after it is shown once.
- Spending figures come from `spend_accounts`, the ledger's running totals, never from traces.

## Approaches

1. **Check in the background (chosen).** A loop in the trace worker reads `spend_accounts` every 15 seconds and records crossings. The request path is untouched. Cost: up to one interval of delay.
2. **Check when a request settles.** The gateway would compare after each `tomato_move`. No delay, but it adds a query to every request and puts outbound concerns in the gateway.
3. **PostgreSQL trigger on `spend_accounts`.** Exact and immediate, but ledger logic is changed only by new migrations, and a trigger is harder to test and to roll back.

## How it works

### Data (migration 0014)

- `spend_alert_settings`: `team_id` (PK, FK teams), `thresholds` (smallint array, 0 to 3 values, each 1 to 100, unique), `webhook_url`, `signing_secret`, `enabled` (the team's own switch is setting thresholds; this is the administrator's off switch), `updated_at`.
- `spend_alerts`: `id`, `team_id`, `period` (month start), `threshold` (null for a test), `test` bool, `spent_inr`, `budget_inr`, `created_at`, `state` (`pending`, `delivered`, `failed`), `attempts`, `next_attempt_at`, `last_result` (an HTTP status or a short error kind, never a body), `delivered_at`. A partial unique index on `(team_id, period, threshold) WHERE NOT test` makes "once a month" a database guarantee.
- No `tomato_config` notification: the gateway does not read either table.

### The check (trace worker)

Every `TOMATO_ALERT_CHECK_SECONDS` (15): for each team with `enabled` settings, at least one threshold, a webhook address and a budget above 0, read this month's `spent_inr` for the deployment's provider mode. For each threshold with `spent >= budget * threshold / 100`, insert an alert with `ON CONFLICT DO NOTHING`. Settled spend only: held amounts may be released. Several worker replicas are safe: duplicates fail the unique index.

The ledger refuses a request once its worst-case hold no longer fits, so settled spend can stop short of the budget and a 100% alert would never fire. So when the gateway refuses a team for its budget, it sets a Redis mark for the team and month (`tomato:budget_refused:<team>:<YYYY-MM>`, 40-day expiry), only on that refusal and never on a normal request. The check treats the mark as reaching 100%. Added while planning, after reading the ledger (`shared/billing.py`).

### Delivery (trace worker)

Due alerts are claimed with `FOR UPDATE SKIP LOCKED`. Each is a `POST` with a JSON body:

```json
{"type": "spend.threshold", "alert_id": "…", "team": {"id": "…", "name": "…"},
 "threshold_percent": 80, "spent_inr": "40.00", "budget_inr": "50.00", "month": "2026-12", "sent_at": "…"}
```

A test has `"type": "spend.test"` and no threshold. Headers: `X-Tomato-Alert-Id`, `X-Tomato-Timestamp`, and `X-Tomato-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>" with the secret>`. Delivery is at least once; the alert ID lets the receiver drop repeats.

2xx is delivered. Anything else, a timeout (5 seconds) or a refused address retries after 30 s, 2 min, 10 min, 30 min, then hourly, until 24 hours after the alert was made, then `failed`. Redirects are not followed, and at most 4 KB of the answer is read.

### Address safety (`shared/webhooks.py`)

- `https` only. The host is resolved, and every address must be public (`ipaddress` `is_global`, not multicast). The request goes to the checked address, with the host name for TLS and `Host`, so a DNS answer cannot change between the check and the call.
- The address is checked when saved, with a plain-words refusal, and again at every delivery.
- `TOMATO_WEBHOOK_ALLOW_PRIVATE=true` allows `http` and private addresses for local tests only. A deployed environment refuses to start with it, as with fixture mode.

### APIs

Client (`/api/client`, the `tomato_client` cookie; changes need `X-Tomato-Client`):

- `GET /alerts`: thresholds, the address, whether a secret is set, `enabled`, and the 20 latest alerts.
- `PUT /alerts`: thresholds and address. Returns the secret only when one is made.
- `POST /alerts/secret`: replaces the secret and returns it once.
- `POST /alerts/test`: queues a test alert.

Admin (`/api/admin`, the console session or the admin token):

- `GET /teams/{id}/alerts`: the same view, without the secret.
- `PATCH /teams/{id}/alerts`: `{"enabled": bool}`.
- The Budgets report gains each team's thresholds, `enabled` and its latest alert.

Every change is audited: `client <prefix>` or the admin as actor, no address or secret in the audit details beyond the host name. Then `scripts\api-types.ps1`.

### Pages

- Client page: an "Alerts" section under Settings with three threshold fields, the address, Save, "Replace the secret", "Send a test alert", the one-time secret box (like a new key), and a list of recent alerts with their state.
- Console Budgets page: an alerts column with the thresholds and latest alert, and a "Switch off" / "Switch on" button.

## Evidence

- pytest: thresholds, once a month, a test alert, retries and give-up, signature, refused addresses (loopback, private, link-local, `http`, Docker service names), the off switch, the client/admin scoping, and 20 parallel checks after a crossing giving exactly one alert.
- `scripts\alerts-demo.ps1`, against the local stack in fixture mode: a team with an alert at 50% and a local receiver, requests through the gateway until the crossing, the measured time from the settling request to delivery over several runs, then 50 parallel requests across the 100% threshold and a count of deliveries. Labelled synthetic fixture runs.
- A browser test of the client Alerts section and the console switch, with the accessibility check.

## Left to the builder

Names of modules and components, the exact back-off implementation, page layout within the existing styles.

## Builder's calls recorded here

- The sender lives in the trace worker, the existing home for background jobs, rather than a new service, so `/api/health` and `ServiceName` do not change.
- The secret is kept in the database to sign with; it cannot be hashed like API keys.
- Settled spend only, not held amounts.
