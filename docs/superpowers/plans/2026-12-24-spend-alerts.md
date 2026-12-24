# Spend alerts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Teams get a signed webhook, once a month per threshold, when settled spend crosses a share of the monthly budget, and see alerts on the client page and the console.

**Architecture:** Two new tables (migration 0014). A check-and-deliver loop in the trace worker reads `spend_accounts`, records crossings under a unique index and posts them through an address-checked sender in `shared/webhooks.py`. Control gains client and admin alert routes; the web app gains an Alerts section and a console switch.

**Tech Stack:** Python 3.12, FastAPI, async SQLAlchemy, Alembic, httpx, pytest; Next.js 16.5, openapi-fetch, SCSS modules, Playwright.

**Spec:** [docs/superpowers/specs/2026-12-24-spend-alerts-design.md](../specs/2026-12-24-spend-alerts-design.md)

## Global Constraints

- Thresholds: 0 to 3, whole percent 1 to 100, no repeats. Defaults offered on the page: 80 and 100.
- Check interval `TOMATO_ALERT_CHECK_SECONDS`, default 15, range 1 to 300.
- Delivery: POST, 5 s timeout, no redirects, read at most 4 KB, 2xx is delivered. Retries after 30 s, 2 min, 10 min, 30 min, then hourly, until 24 h after the alert was made, then `failed`.
- Headers `X-Tomato-Alert-Id`, `X-Tomato-Timestamp`, `X-Tomato-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">`.
- `https` only and public addresses only, unless private webhooks are allowed: allowed by default only when `TOMATO_ENV=local`; `TOMATO_WEBHOOK_ALLOW_PRIVATE=true` is refused in a deployed environment.
- No prompt, reply, key, request ID, model name or signing secret in an alert, log line, trace or audit entry. Audit details name the webhook's host only.
- Spend comes from `spend_accounts` for the deployment's provider mode and the Asia/Kolkata month (`shared.billing.Period`).
- Services never import each other. After control routes change, run `scripts\api-types.ps1`. Migrations stay compatible with the previous release (new tables only).

## Review Focus

1. **A team that never quite reaches 100%.** The ledger refuses a request when its worst-case hold no longer fits, so settled spend can stop below the budget forever and a 100% alert would never fire. Expected: the 100% threshold also fires the first time this month the gateway refuses the team for its budget. Task 3 adds the refusal marker; Task 4's `test_a_budget_refusal_counts_as_reaching_100_percent` pins it.
2. **The budget is lowered mid-month below what is already spent.** Expected: every threshold now passed fires once at the next check, not more. Task 4: `test_lowering_the_budget_fires_each_passed_threshold_once`.
3. **A webhook host that resolves to a public and a private address, or changes its answer between save and send.** Expected: refused if any address is not public, and the request goes to the address that was checked. Task 2: `test_a_host_with_any_private_address_is_refused`, `test_the_request_goes_to_the_checked_address`.
4. **The receiver is slow or answers with a huge body or a redirect.** Expected: 5 s timeout, at most 4 KB read, a redirect counts as a failure and is not followed. Task 2: `test_slow_redirecting_and_huge_answers_fail_without_following`.
5. **Two worker replicas delivering at once.** Expected: each alert is posted once per attempt. Task 4: `test_two_workers_deliver_each_alert_once`.

---

### Task 1: Tables and settings

**Files:**
- Create: `python-tomato/migrations/versions/0014_spend_alerts.py`
- Modify: `python-tomato/shared/models.py`, `python-tomato/shared/config.py`
- Test: `python-tomato/tests/test_spend_alerts.py` (new), `python-tomato/tests/test_config.py`

**Interfaces:**
- Produces: `SpendAlertSettings` (`team_id` PK FK teams, `thresholds: list[int]` SMALLINT[] default `{}`, `webhook_url: str | None`, `signing_secret: str | None`, `enabled: bool` default true, `updated_at`), `SpendAlert` (`id` UUID, `team_id`, `period: date`, `threshold: int | None`, `test: bool`, `spent_inr`, `budget_inr` MONEY, `created_at`, `state` String(16) `pending|delivered|failed`, `attempts: int`, `next_attempt_at`, `last_result: str | None` String(64), `delivered_at`), partial unique index `uq_spend_alerts_once` on `(team_id, period, threshold) WHERE NOT test`, index `(state, next_attempt_at)`, index `(team_id, created_at)`.
- Produces: `TraceWorkerSettings.alert_check_seconds: float = Field(15, ge=1, le=300)`, `ServiceSettings.webhook_allow_private: bool | None = None` and property `private_webhooks_allowed -> bool` (`env is LOCAL` when None). Validator: `True` with a deployed env raises `"TOMATO_WEBHOOK_ALLOW_PRIVATE=true is not allowed in a deployed environment"`.
- Grants: `tomato_app` may select, insert and update both tables, delete `spend_alerts` only (follow `shared/db_roles.py`).

- [ ] Step 1: tests `test_alerts_fire_once_a_month_by_index` (second insert of the same team, period and threshold raises IntegrityError; a test alert with null threshold twice does not) and `test_private_webhooks_are_refused_when_deployed`.
- [ ] Step 2: run them, expect failures (no table, no setting).
- [ ] Step 3: models, migration 0014 (down 0013), settings, role grants.
- [ ] Step 4: run them plus `tests/test_db_roles.py tests/test_migrations*.py`, expect pass.

### Task 2: Address-checked, signed sender

**Files:**
- Create: `python-tomato/shared/webhooks.py`
- Test: `python-tomato/tests/test_webhooks.py`

**Interfaces:**
- Produces: `class RefusedAddress(ValueError)` with a plain-words message; `async def check_address(url: str, *, allow_private: bool) -> CheckedAddress` (`CheckedAddress(url, host, port, ip)`); `def sign(secret: str, timestamp: str, body: bytes) -> str` returning `"sha256=<hex>"`; `async def post(address: CheckedAddress, body: bytes, headers: dict[str, str], *, timeout: float = 5) -> str` returning the result text stored in `last_result` (`"200"`, `"timeout"`, `"redirect 302"`, `"refused"`...), never raising for network errors; `def new_secret() -> str` (`"whsec_" + token_urlsafe(32)`).
- `post` connects to `address.ip`, sends `Host: address.host` and the `sni_hostname` request extension, `follow_redirects=False`, and streams at most 4096 bytes.

- [ ] Step 1: tests: `test_signature_matches_a_known_value` (fixed secret, timestamp, body → fixed hex), `test_http_and_private_addresses_are_refused` (http://, https://127.0.0.1, https://10.0.0.1, https://169.254.169.254, https://[::1], https://localhost, a bare name like https://control), `test_a_host_with_any_private_address_is_refused` (resolver stub returns one public and one private address), `test_the_request_goes_to_the_checked_address`, `test_slow_redirecting_and_huge_answers_fail_without_following` (local receiver with `allow_private=True`), `test_private_addresses_pass_only_when_allowed`.
- [ ] Step 2: run, expect import failure.
- [ ] Step 3: implement; resolution with `asyncio.get_running_loop().getaddrinfo`, public means `ip.is_global and not ip.is_multicast`; resolution injectable for tests.
- [ ] Step 4: run, expect pass.

### Task 3: The gateway marks a budget refusal

**Files:**
- Modify: `python-tomato/apps/gateway/metering.py` (where `refusal` builds the 429 for `Limit.BUDGET`), gateway wiring that has Redis
- Create: `python-tomato/shared/alert_marks.py`
- Test: `python-tomato/tests/test_spend_alerts.py`

**Interfaces:**
- Produces: `def refused_key(team_id: uuid.UUID, period: date) -> str` (`"tomato:budget_refused:<team>:<YYYY-MM>"`), `async def mark_refused(redis, team_id, period) -> None` (SET with 40-day expiry, errors logged and swallowed), `async def was_refused(redis, team_id, period) -> bool`.
- Off the normal path: only a request that is about to be refused for its budget writes it, without awaiting longer than the dependency timeout.

- [ ] Step 1: test `test_a_budget_refusal_is_marked_for_the_month` through the gateway app with a zero-left budget; the key exists afterwards and a token-cap refusal sets nothing.
- [ ] Step 2–4: fail, implement, pass. Also run `tests/test_metering*.py tests/test_gateway*.py`.

### Task 4: Check and deliver in the trace worker

**Files:**
- Create: `python-tomato/apps/trace_worker/alerts.py`
- Modify: `python-tomato/apps/trace_worker/app.py` (one more background task)
- Test: `python-tomato/tests/test_spend_alerts.py`

**Interfaces:**
- Consumes: Task 1 models and settings, Task 2 `check_address`, `sign`, `post`, Task 3 `was_refused`.
- Produces: `class Alerts(engine, redis, settings, *, clock=..., post=webhooks.post, resolve=...)` with `async def check() -> int` (alerts made), `async def deliver() -> int` (attempts made), `async def run_forever() -> None`. Back-off delays as a module constant `RETRY_AFTER = (30, 120, 600, 1800)` then 3600, `GIVE_UP = timedelta(hours=24)`.
- The body is exactly the spec's JSON, `separators=(",", ":")`, money as strings with 2 decimals, `month` as `YYYY-MM`.

- [ ] Step 1: tests: `test_each_threshold_fires_once_a_month`, `test_a_budget_refusal_counts_as_reaching_100_percent`, `test_lowering_the_budget_fires_each_passed_threshold_once`, `test_no_alert_without_an_address_or_when_switched_off_or_with_a_zero_budget`, `test_twenty_parallel_checks_make_one_alert`, `test_two_workers_deliver_each_alert_once`, `test_failures_retry_then_give_up_after_a_day` (clock stub), `test_the_body_and_signature_are_what_the_receiver_checks`, `test_the_body_has_no_request_text_or_model`.
- [ ] Step 2–4: fail, implement, pass.

### Task 5: Client and admin routes

**Files:**
- Create: `python-tomato/apps/control/alerts.py`
- Modify: `python-tomato/apps/control/client.py`, `python-tomato/apps/control/app.py`, `python-tomato/apps/control/reports.py` (`TeamBudget` gains `alerts: BudgetAlerts | None`)
- Test: `python-tomato/tests/test_spend_alerts.py`; regenerate `web-tomato/lib/api/control.ts` and `control.openapi.json` with `scripts\api-types.ps1`

**Interfaces:**
- Produces in `apps/control/alerts.py`: models `ClientAlertSetup(thresholds, webhook_url, has_secret, enabled)`, `ClientAlertUpdate(thresholds: list[int], webhook_url: str | None)` (extra forbid), `ClientAlertItem(id, threshold, test, spent_inr, budget_inr, created_at, state, attempts, last_result, delivered_at)`, `ClientAlerts(setup, recent: list[ClientAlertItem], secret: str | None)`, `AdminAlertSwitch(enabled: bool)`, `BudgetAlerts(thresholds, enabled, latest: ClientAlertItem | None)`; functions `async def view(session, team_id) -> ClientAlerts`, `async def save(session, team_id, update, *, actor, allow_private) -> ClientAlerts`, `async def replace_secret(session, team_id, *, actor) -> str`, `async def queue_test(session, team_id, *, actor, zone) -> ClientAlertItem`, `def create_admin_alerts_router(settings) -> APIRouter` with `GET /teams/{team_id}/alerts`, `PATCH /teams/{team_id}/alerts`.
- Client routes in `client.py`: `GET /alerts` (Client), `PUT /alerts`, `POST /alerts/secret`, `POST /alerts/test` (Changer). A test needs an address; a refused address is 422 with the `RefusedAddress` message; unknown team 404 for admin.
- Audit actions: `alerts.saved` (thresholds, host), `alerts.secret_replaced`, `alerts.test_queued`, `alerts.switched` (enabled).

- [ ] Step 1: tests: `test_a_client_sets_alerts_and_sees_its_secret_once`, `test_thresholds_are_checked` (0, 101, repeats, four values → 422), `test_a_private_address_is_refused_in_plain_words`, `test_alert_changes_need_the_dashboard_header`, `test_a_team_sees_only_its_own_alerts`, `test_an_administrator_switches_a_team_off_and_sees_it_on_budgets`, `test_the_secret_never_reaches_the_audit_log_or_admin_view`.
- [ ] Step 2–4: fail, implement, pass. Then `scripts\api-types.ps1`, check its diff is additions only.

### Task 6: Pages

**Files:**
- Create: `web-tomato/app/client/alerts.tsx`
- Modify: `web-tomato/app/client/client.tsx`, `web-tomato/app/client/client.module.scss`, `web-tomato/app/(console)/overview.tsx` (Budgets list), its SCSS module
- Test: `web-tomato/e2e/alerts.spec.ts`

**Interfaces:**
- Consumes: the Task 5 routes via `client` and `control` from `lib/api/client.ts`, and `Load` from `app/client/manage.tsx`.
- Client page: section "Alerts" with fields "First alert at, in percent", "Second alert at", "Third alert at" (empty = none, prefilled 80 and 100 when nothing is set), "Webhook address", buttons "Save alerts", "Replace the secret", "Send a test alert"; the one-time box "Copy this secret now" with `data-testid="new-secret"`, "Copy secret", "I have saved it"; a list "Recent alerts" with threshold or "Test", amounts, state and time.
- Console Budgets row: the thresholds, the latest alert's state, and a button "Switch alerts off" / "Switch alerts on" with an aria-label naming the team.

- [ ] Step 1: e2e test `a team sets an alert, sends a test, and an administrator switches it off`: sets 50 and 90 with a local receiver started by the test on 127.0.0.1, saves, reads the secret once, sends a test and waits for "Delivered", runs the accessibility check, takes `test-results/pages/client-alerts.png`, then on the console switches the team's alerts off and sees "Alerts off".
- [ ] Step 2–4: fail against the running stack, implement, pass. Typecheck and lint clean.

### Task 7: Demonstration and evidence

**Files:**
- Create: `python-tomato/devtools/alerts_demo.py`, `scripts/alerts-demo.ps1`
- Modify: `CLAUDE.md` (one rule line), `docs/architecture.md`, `docs/progress.md`, `docs/deployment.md` (the trace worker now makes outbound calls)

- [ ] Step 1: the demo, against the local stack in fixture mode with an in-process receiver: for 5 fresh teams, set the budget to 10 times one request's settled cost (read from `/api/admin/metrics/budgets`) and an alert at 50%, send requests one at a time, and record the time from the response of the request that crossed to the receiver's POST; print min, median and max. Then one team with alerts at 100% and 50 parallel requests across its budget: print how many were refused and how many deliveries arrived (expect 1 for 100%). Verify each signature. Label the output synthetic fixture runs. Teams deactivated at the end.
- [ ] Step 2: run it, record the printed numbers as they are.
- [ ] Step 3: full pytest, ruff, mypy, web typecheck/lint, full e2e, secret scan; update the docs with evidence and mark CI pending.
