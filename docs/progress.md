# Progress

- [x] Phase 00: Repository and local runtime (native checks passed; Compose checks pending, see below)
- [x] Phase 01: Control API, teams and test hooks (native checks passed; same Docker and CI checks pending)
- [x] Phase 02: OpenAI contract and two providers (offline checks and the live SDK check on both providers passed)
- [x] Phase 03: Routing and outage recovery (offline checks passed; live fallback seen on real 429s; live drills pending)
- [x] Phase 04: Guardrails and safe output (offline checks passed; live structured output passed on both providers)
- [x] Phase 05: RPM, token budgets and rupee accounting (offline checks passed; live calls all settled from reported usage; comparison with the providers' own billing pending)
- [x] Phase 06: Semantic cache (offline checks and CI passed)
- [x] Phase 07: Traces and dashboard APIs (offline checks and CI passed; live traces matched the refund agent and the evaluator)
- [x] Phase 08: Prompt registry and asynchronous evals (offline checks and CI passed; live comparison run)
- [x] Phase 09: Refund-resolution agent (offline checks and CI passed; live on both providers passed)
- [x] Phase 10: Next.js operations console (native checks passed; CI web and Compose jobs passed)
- [x] Phase 11: Contract audit and performance (native checks and CI passed; live evaluator 73 of 73; live load test and drills pending)
- [x] Phase 12: Deployment and evaluator walkthrough (built and checked locally; deployment, public checks and live checks pending)
- [ ] Phase 13: Optional extensions (A, Hindi redaction; B, read-only MCP metrics; C, A/B experiments; D, shadow traffic: built and measured; CI passed. E, spend alerts: built and measured locally; CI pending)

## Ready to submit, 26 December 2026

The live site became the evaluator deployment: `vercel.sh` sets `TOMATO_ENV=evaluator` and `TOMATO_EVAL_ENABLED=true`, with INR 200 a month for all evaluator teams together. Before this, `/api/eval/*` answered 404 there. `ARCHITECTURE.md` (new) is a one-page overview, and the README now has the live link, a way to try it without signing in, and the live eval figures from 23 December.

First real chat on the live site, sent by the user: Groq, `openai/gpt-oss-20b`, first attempt, 84 tokens in and 80 out, INR 0.003973, settled from reported usage. The fix for calls between services, below, works there too.

### Checked on the live site after the merge (`e7da90c`)

| Check | Result |
|---|---|
| `/api/eval/providers`, `/api/eval/team`, a zero budget, a blocked topic | 200, 200, refused with 429, refused with 400 |
| A plain chat, a stream, and `X-Tomato-Chaos: fail-provider=groq` | Groq answered; the stream ended with `[DONE]`; Gemini answered in Groq's place. INR 0.015 |
| `scripts\refunds.ps1 -Live` against the site, run by the user | 7 of 8. Finding every call's trace failed, because the workers are off. INR 0.13 |
| Admin sign-in and `/shop` in Chrome | Passed: a wrong code, a refund with confirmation, sign-out. The agent read the hostile note and still refused. INR 0.12 |

Found there: replies showed Markdown bold as `**Confirm**`. The agent now removes the asterisks. `tests/test_refunds.py`: 30 passed, and the new test fails without the fix.

That fix is live (`5efabc8`).

The user then found "The assistant can't answer right now" on `/shop`. The gateway's log showed Groq answering 400 with `tool_use_failed` once and `output_parse_failed` once: its model had written a broken reply. The gateway took that for a bad request, so it tried nothing else. It now counts these codes, and `json_validate_failed`, as malformed replies, which move to another model. Provider and routing tests: 89 passed. The refund test for a failing provider now covers this case too.

That fix is live (`56dfcf9`). The README told evaluators to sign in at `/client` with an evaluator key, which that page refuses by design (401 on the live site). The README now says so.

Pending: seeing either fix handle a real reply on the live site, the workers with real traffic, and other browsers and phones. Whether Groq bills for such a reply is not documented where we looked. The ledger records no charge.

The README now shows four console pages, for readers without an admin sign-in. The pictures are in `docs/images`, taken on the local app with fixture providers and a made-up team, and each was checked by eye for keys, tokens and names. The first try at the overview showed HTTP 500 in four panels: the control service's database calls had timed out just after a start on a busy PC. A second try had none; the cause was not looked into further.

`/client` and `/shop` were added the same way. The start of the key on `/client` is covered in the picture, and that key was revoked afterwards (401).

## Calls between services on Vercel, 26 December 2026

With one image stage per part (`84d80e3`), the gateway, control API and refund agent run on Vercel. PostgreSQL and Redis answered, wrong keys got 401, and a first request took about 6 seconds. But `/api/health` could not reach the gateway or the refund agent (`ConnectError`).

A throwaway preview showed why. Vercel signs calls between services with its own certificate and adds that to the system's list, `/etc/ssl/certs/ca-certificates.crt`. httpx only trusts the list it ships with (`CERTIFICATE_VERIFY_FAILED`). With the system's list the same call reached the gateway.

Fix: the three clients that call another service (control API, refund agent, eval worker) use the system's list, `system_certificates` in `shared/service.py`. Certificates are still checked, and provider calls are unchanged.

`tests/test_private_links.py` runs a real HTTPS server with a private certificate: 3 passed, and all 3 failed with the fix removed.

Pending: this fix on Vercel, admin sign-in, streaming, pausing, the daemon, and a real chat.

## First deployment of the whole platform on Vercel, 26 December 2026

The user created free Neon and Upstash databases, ran the setup and approved going live. `8ff07e6` built and deployed. The four public pages opened, but every `/api` and `/v1` request answered 500: Vercel ran the image's default command ("Choose a service") and not the `command` in `vercel.json`, although its docs and schema allow it there. The cause inside Vercel is unknown.

Fix: `Dockerfile` has one stage per part with its own command, and `vercel.json` names the stage (`Dockerfile#gateway`). The default stage is unchanged, so Compose is too.

| Check | Result |
|---|---|
| `vercel.json` against Vercel's schema, ruff, mypy | passed |
| `tests/test_vercel.py`, without the setup test, on Windows | passed, 4 skipped (they need Linux) |
| Gateway, control API and refund agent run on this PC with the demo's databases and a 10-second database limit | ready, no errors. With the normal 2 seconds the database check timed out: a new connection from here takes 1.7 seconds and a query 0.5 |

Pending: the image build with stages (CI), this fix on Vercel, sign-in, streaming, pausing, the daemon, and a real chat.

## The whole platform on Vercel, as a demo, 25 December 2026

The user chose a free Vercel demo for the backend. Prepared, not deployed: no database, Redis or variables exist yet. Setup and limits: [deployment.md](deployment.md#everything-on-vercel-demo).

- `vercel.json` (new): the web app, gateway, control API and refund agent as services, and both workers as one daemon, off by default.
- `python-tomato/vercel.sh` (new): starts one part with only the secrets it may have.
- `shared/service.py`, `apps/gateway/app.py`, `apps/gateway/traces.py`: with `TOMATO_FINISH_BEFORE_REPLY=true`, a reply ends only after its ledger, cache and trace work.
- `apps/control/app.py`: `/api/health` can ask the gateway and refund agent directly.
- `shared/db_roles.py`: works for a database owner who is not a superuser, and refuses a services' role that has such rights.
- `devtools/vercel_setup.py`, `scripts/vercel-setup.ps1` (new), `web-tomato/next.config.ts`, `Dockerfile`, `tests/test_vercel.py` (new), `tests/test_health.py`, `docs/deployment.md`.

| Check | Result |
|---|---|
| Python tests on Windows | 994 passed, 4 skipped (they need Linux). The other 46 lacked the downloaded encoder in that copy. With it, their six files passed: 203 tests |
| ruff, mypy, web lint, types and build with `TOMATO_API_BESIDE=1`, secret scan | passed |
| `vercel.sh` in Git Bash with a stand-in Python: secrets, a worker that dies, SIGTERM | passed |
| The non-superuser and finish-before-reply tests, with their fixes removed | failed, as they should |

Pending: the container image and `vercel.sh` on Linux (CI), and everything on Vercel itself: services, bindings, streaming, pausing and the daemon.

## First Vercel build: the install step, 25 December 2026

The user asked for the web pages alone on Vercel, with no API server yet. The Vercel project `tomato` (free plan) has `TOMATO_API_ORIGIN=https://api.invalid`, a reserved name nobody can own, so the pages open and say that the API can't answer. Nobody can sign in there.

The first build failed: Vercel reported no `packageManager` in `package.json` and used its own pnpm, which stopped with `ERR_PNPM_BROKEN_LOCKFILE`. `ENABLE_EXPERIMENTAL_COREPACK=1` did not help, so the deployment guide no longer asks for it. `vercel.json` now names pnpm 12.30.1 in the install command and runs `next build` directly.

Changed files: `web-tomato/vercel.json`, `python-tomato/tests/test_proxy_routes.py` (the version must match `package.json`), `docs/deployment.md` and this file.

| Check | Result |
|---|---|
| The new install and build commands in a clean clone, on Windows, with the placeholder address | passed |
| `tests/test_proxy_routes.py`, lint and format of the test file | passed |

The build on Vercel passed, CI passed on the pull request, and the four public pages opened at https://tomato-alpha-indol.vercel.app.

## The overview's vine no longer touches the headline, 25 December 2026

Found on the running app at 1,200 pixels; the redesign had been looked at only at 390, 768 and 1,440. The headline has a fixed width, but the vine started at 40% of the page, so they met on narrower windows. The vine now has a column of its own, and moves under the headline at 1,100 pixels and below.

CI then failed once ([run 51812192644](https://github.com/eshakar/Tomato/actions/runs/51812192644)): "the page scrolls sideways", by 92 pixels, just after a test shrank the window. Until the vine has measured the new size, its labels stay where they were, and one stuck out past the page. The vine now clips them. The redesign had this fault too; it showed only when the check ran in that moment.

Changed files: `overview.module.scss`, `components/vine-scene.tsx`, `components/vine.module.scss`, `e2e/pages.spec.ts` and this file.

| Check | Result |
|---|---|
| New browser test at 390, 1000, 1101, 1200 and 1440 pixels | failed before the fix at 1101, passes now |
| The same test with a label forced far outside | failed before the clipping, by 2,265 pixels; passes now |
| The test that failed in CI, six more times | 6 of 6 |
| All browser tests, separate native stack, fixture providers, `TOMATO_EVAL_ENABLED=true` | 31 of 31 |
| Lint, typecheck, production build | passed |
| Overview looked at by day at the same widths and at 1920 | no overlap |

CI passed on the pull request ([run 51815774547](https://github.com/eshakar/Tomato/actions/runs/51815774547)) and on `main` ([run 51816320183](https://github.com/eshakar/Tomato/actions/runs/51816320183)).

## Glasshouse: a new design for the whole web app, 25 December 2026

The user asked for a full redesign with React Bits, React Three Fiber, GSAP, Framer Motion, Aceternity UI and ThreeUI, saw a mockup and approved it. The design is in [superpowers/specs/2026-12-25-glasshouse-design.md](superpowers/specs/2026-12-25-glasshouse-design.md). No API, sign-in flow or figure changed.

Changed files: everything that draws a page in `web-tomato/app` and `web-tomato/components`; new `components/glass.tsx`, `vine.tsx`, `vine-scene.tsx`, `condensation.tsx`, `lib/ripeness.ts`, `styles/_kit.scss`; `package.json` (Gabarito, `@hugeicons/react`, `@hugeicons/core-free-icons`); `e2e/pages.spec.ts`; `THIRD_PARTY_LICENSES.md`, `CLAUDE.md`, `docs/architecture.md`, the design document and this file. Nothing in `python-tomato` changed.

One rule changed: 3D code used to wait for a click everywhere. Now the tomatoes fetch it too, after the page has loaded. The provider picture still waits for a click. The old test for that signed in on the overview, so it now starts after the sign-in. A new test holds the 3D code back and checks that the overview's figures appear without it.

| Check | Result |
|---|---|
| Lint, generated API types, typecheck, production build | passed |
| Browser tests on a separate native stack, fixture providers, `TOMATO_EVAL_ENABLED=true` | 30 of 30 (29 before, plus the new one), including axe A and AA and no sideways scrolling at 390, 768 and 1440 pixels, by day |
| After a last change to the vine's layout at tablet width | 30 of 30 again |
| The same axe and overflow check by night, 11 pages at 390 and 1440 pixels | 22 of 22 clean |
| Text contrast worked out from the colour values, day and night | at least 4.5, and 3 for control borders |
| Pages looked at as pictures, day and night | done; faults found this way were fixed |
| Longest stop of the page while the sign-in tomato loads (one run each, headless Edge, Intel graphics) | 1,921 ms at first, 163 ms now |
| `devtools.secret_scan` | 0 findings |

An earlier run of the browser tests failed 7 of 30 by timeouts. The cause was in this change: three.js built the reflections on the main thread. They are now painted on a small canvas, and the first frame waits until the shaders are ready.

CI passed on the pull request ([run 51808833322](https://github.com/eshakar/Tomato/actions/runs/51808833322)) and on `main` ([run 51809426544](https://github.com/eshakar/Tomato/actions/runs/51809426544)).

Pending: Safari and Firefox, a real phone, and a screen reader. The platform that was already running on port 8080 ignored `X-Tomato-Chaos`, so the fallback test fails there with the old pages too.

## Semantic cache fix: "that" in a question, 24 December 2026

"What is the gas that plants absorb?" bypassed the cache as `personal_context`, because any "that" was refused. A "that" which joins a clause directly after "what/who is the X" is now allowed. Every other "that" is still refused.

Changed files: `python-tomato/apps/gateway/questions.py`, `apps/gateway/cache.py` (`RULES_VERSION` 2, so earlier cached answers are not reused), `tests/test_questions.py`, `docs/architecture.md`, this file.

| Check | Result |
|---|---|
| `pytest` | 1018 passed (998 before, plus 20 new cases) |
| Lockfile, ruff, ruff format, mypy (win32 and linux) | clean |
| `devtools.secret_scan` | 0 findings |
| Labelled pairs measured again | unchanged: 0 false hits, 21 of 25 and 16 of 20 at 0.85 |
| 8,778 generated "that" pairs that ask different things | 0 match |
| Restarted native gateway, fixture providers | 9 of 9 as expected: the repeated question and "What's the gas..." hit, three different questions missed, three pointing "that" bypassed. "That is hunted" scored 0.914 against "that hunts" and was refused for wording |
| `scripts\smoke.ps1` | passed |

Not repeated: the encoder and vector search timings, because neither changed. CI passed on the pull request (`d4e83a3`: 1018 Python tests, 29 of 29 browser tests, load step with 1,886 of 1,886 traces) and on `main` after the merge (`8d33b1a`).

The first CI run failed in the load step, for an older reason: `devtools/load_test.py` stopped waiting for traces at the number of sampled requests (1,731), while the ledger held 1,882 calls, so it counted 1,847 traces too early. It now waits for every call in the ledger. The comparisons are unchanged. A local run found 1,858 of 1,858.

## Phase 13 evidence: spend alerts (extension E), 24 December 2026

The spec lists extensions A to D. The user chose spend alerts as E and approved the design in [superpowers/specs/2026-12-24-spend-alerts-design.md](superpowers/specs/2026-12-24-spend-alerts-design.md); the plan is [superpowers/plans/2026-12-24-spend-alerts.md](superpowers/plans/2026-12-24-spend-alerts.md). How it works: [architecture.md](architecture.md#spend-alerts).

### Changed files

- `python-tomato/shared/models.py`, `migrations/versions/0014_spend_alerts.py` (new): `spend_alert_settings` and `spend_alerts`, with the partial unique index that makes each threshold fire once a month per team.
- `python-tomato/shared/webhooks.py` (new): address check (public addresses only), pinned connection, signing, a bounded post.
- `python-tomato/shared/alert_marks.py` (new), `apps/gateway/metering.py`, `apps/gateway/app.py`: the gateway marks a team refused for its budget, in Redis.
- `python-tomato/apps/trace_worker/alerts.py` (new), `apps/trace_worker/app.py`: the 15-second check and delivery with retries.
- `python-tomato/shared/config.py`: `TOMATO_WEBHOOK_ALLOW_PRIVATE` (refused when deployed) and `TOMATO_ALERT_CHECK_SECONDS`.
- `python-tomato/apps/control/alerts.py` (new), `client.py`, `app.py`, `reports.py`: the client routes (`GET`/`PUT /api/client/alerts`, `POST .../secret`, `POST .../test`), the admin switch (`GET`/`PATCH /api/admin/teams/{id}/alerts`), alerts on the budgets report, and `team_id` on `/api/admin/metrics/budgets`.
- `web-tomato/app/client/alerts.tsx` (new), `client.tsx`, `client.module.scss`: the Alerts section on the client page.
- `web-tomato/app/(console)/overview.tsx`, `overview.module.scss`, `lib/format.ts`: each team's alerts and the switch on the overview's budget list; the list asks for the picked team.
- `web-tomato/lib/api/control.ts`, `control.openapi.json`: regenerated.
- Tests: `tests/test_spend_alerts.py`, `test_webhooks.py`, `test_alert_routes.py` (new), `web-tomato/e2e/alerts.spec.ts` (new).
- `python-tomato/devtools/alerts_demo.py`, `scripts/alerts-demo.ps1` (new): the demo below.
- `CLAUDE.md`, `docs/architecture.md`, `docs/deployment.md`, this file.

### Checks

| Check | Result |
|---|---|
| `pytest` | 998 passed (996 before the review fix, plus its 2 tests) |
| ruff, ruff format, mypy (180 files) | clean |
| `scripts\api-types.ps1` | regenerated; only additions |
| Web typecheck and lint | clean |
| `scripts\e2e.ps1 -BaseUrl http://127.0.0.1:8090` | 28 of 29. The new alerts test passed: thresholds 50 and 90, the secret shown once, a test alert queued and listed, accessibility at desktop and no overflow at 375 px, then the administrator switched the team off and the client page showed it. The failure is the traces fallback test, which needs `TOMATO_EVAL_ENABLED=true`, as before |
| `devtools.secret_scan` | 0 findings |

The browser test checks that a test alert is queued, not that it arrives: in CI the trace worker runs in a container and cannot reach the test's machine. Delivery is covered by the Python tests and the demo.

### Measured (synthetic: native stack, fixture providers, `scripts\alerts-demo.ps1`)

A receiver on this machine checked every signature. The alert check runs every 15 seconds, so the delay is mostly waiting for the next check.

| | Result |
|---|---|
| Crossing to alert, 5 teams, alert at 50% of a budget of about 10 requests | min 6.4 s, median 12.9 s, max 13.5 s; every signature correct |
| 50 requests at once across a budget, alert at 100% | 16 answered, 34 refused for the budget, 1 alert received, correctly signed |

An earlier run, before the fix below, gave min 7.4 s, median 12.5 s, max 12.6 s, and the same 16, 34 and 1.

### Found in review and fixed

A worker posted a batch of up to 20 alerts one after another, each allowed about 10 seconds, so a batch of slow receivers could outlast its 60-second lease and a second worker would post the same alerts again. A batch is now posted at once, and each attempt is cut off after 20 seconds. Tests: `test_a_batch_of_slow_receivers_is_posted_at_once`, `test_an_attempt_that_hangs_is_cut_off_inside_the_lease`, both seen failing first.

### Pending

- CI on the commit.
- A real deployment: the trace worker posting to a public receiver over the internet.

### Risks

- An alert reports settled spending only. Money held for calls in progress does not count, so a crossing can show up one check late.
- A receiver that takes longer than 5 seconds is retried, and may get the same alert twice. Receivers should use `X-Tomato-Alert-Id` to ignore repeats.
- The check reads every team with alerts each 15 seconds. That is fine for hundreds of teams; many thousands would need a narrower query.

## Web app on Vercel, 24 December 2026

The user asked to deploy on Vercel, then chose the split: the web app on Vercel, everything else on a server. Vercel cannot run the long-lived services, the two workers or private PostgreSQL and Redis. Setup steps: [docs/deployment.md](deployment.md#web-app-on-vercel). **Nothing is deployed:** no Vercel project, server or domain has been used.

### Changed files

- `web-tomato/next.config.ts`: with `TOMATO_API_ORIGIN` set, `/api` and `/v1` are forwarded there. On Vercel the build stops without it, and a value with a path is refused.
- `web-tomato/vercel.json` (new): install command, the proxy's security headers, and rewrite caching off for `/api` and `/v1`.
- `infra/routes.caddy`: split into `tomato_api`, every API route, and `tomato_routes`, which adds the web app. The routes themselves are unchanged.
- `infra/Caddyfile.api` (new): the API routes with TLS, `Cache-Control: no-store` on API answers without one, and a 308 to the Vercel domain for any other path.
- `infra/compose.api-only.yaml` (new): leaves the `web` container out and points the proxy at `Caddyfile.api`.
- `scripts/deploy.ps1`: uses that file when `TOMATO_WEB_ORIGIN` is set, and `-Action check` refuses a malformed origin or one equal to `TOMATO_DOMAIN`.
- `infra/deploy/*.env.example`: `TOMATO_WEB_ORIGIN`, empty by default.
- `python-tomato/tests/test_compose.py`, `tests/test_proxy_routes.py`: 3 new tests. The Compose test loader now reads tagged mappings too.
- `.github/workflows/ci.yml`: checks both API-only Compose configurations leave out `web`, and runs the API-only Caddy in a container to check its redirect, 404, `no-store` and security headers.
- `docs/deployment.md`: the section and the outstanding steps.

### Checks

| Check | Result |
|---|---|
| `pytest` | 940 passed |
| ruff, ruff format, mypy | clean |
| Web typecheck and lint | clean |
| `scripts\e2e.ps1 -BaseUrl http://127.0.0.1:3100`, through a web build with `TOMATO_API_ORIGIN=http://127.0.0.1:8090` in front of the local stack | 27 of 28. Client and console sign-in, the customer page and its streamed refund chat all worked through the forwarding. The one failure is the traces fallback test, which needs `TOMATO_EVAL_ENABLED=true`, as before |
| `/api/health` through that build | 200 with `Cache-Control: no-store` |
| The API-only Caddy and Compose files | Passed in CI (below). Not run here: Docker is not installed |
| Vercel's own forwarding of cookies and server-sent events | Pending: needs a Vercel project. Its docs do not cover either. Next.js's local forwarding is not the same code |

### CI

[Run 51520403795](https://github.com/eshakar/Tomato/actions/runs/51520403795) on `3d21d89` failed at the new API-only proxy step. The proxy had started; the check itself was wrong: `Invoke-WebRequest -MaximumRedirection 0` throws on a redirect instead of returning it. Commit `b087a69` checks the redirect with `curl`, and its push cancelled that run before the Python job finished.

[Run 51521034119](https://github.com/eshakar/Tomato/actions/runs/51521034119) on `b087a69`: all four jobs passed. On Linux, 940 tests passed. Both API-only Compose configurations left out `web`. The API-only Caddy, run in a container with plain HTTP standing in for TLS, redirected a page to the web origin with its query, answered an unknown API path with 404, `Cache-Control: no-store` and the security headers, and sent `/api/health` on to control. The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on, and the browser tests 28 of 28. CI uses fixtures only, and nothing here used Vercel.

### Risks

- Cookies and streaming through Vercel are untested until a real deployment; step 5 of the setup checks them.
- A forwarded request that sends nothing for 120 seconds is cut off by Vercel. SDK clients and the evaluator should use the API domain directly.
- The API domain stays public, because SDK clients need it. Pages there redirect to the web app.

## Client dashboard editing, 23 December 2026

The user asked that clients can also change things on the dashboard. They chose: keys, and routing and cache settings; limits may be lowered but never raised past the administrator's; any team key may edit.

### What changed

- `PATCH /api/client/settings`: route strategy, allowed models, blocked topics, cache on or off, cache time and similarity, and the three limits. `expected_version` refuses a stale edit with 409.
- `POST /api/client/keys`, `POST /api/client/keys/{id}/rotate` with an overlap, `DELETE /api/client/keys/{id}`, and `DELETE /api/client/cache`.
- Limits: a new `team_limits` table (migration 0013, a new table only) keeps the administrator's values. A client may set a limit up to that value, and a null token cap only when the administrator set none. An administrator's change to a limit moves it.
- Every change needs `X-Tomato-Client`, uses the console's own team functions (so gateways are told through `tomato_config`), and is audited as `client <key prefix>`.
- The dashboard has a Keys section with Create, Replace and Revoke, a one-time key box, and a Settings form. Details in [architecture](architecture.md#the-client-dashboard).

### Changed files

- New: `python-tomato/migrations/versions/0013_team_limits.py`, `web-tomato/app/client/manage.tsx`.
- Changed: `python-tomato/apps/control/client.py`, `apps/control/teams.py`, `shared/models.py`, `tests/test_client_dashboard.py`, `web-tomato/app/client/client.tsx`, `client.module.scss`, `web-tomato/e2e/client.spec.ts`, the generated `web-tomato/lib/api/control.ts` and `control.openapi.json` (additions, and one changed description), `docs/architecture.md`, CLAUDE.md.

### Checks

| Check | Result |
|---|---|
| `tests/test_client_dashboard.py` | 11 passed, 4 of them new: limits go down and back up but not past the administrator's, which follow an administrator's change; routing and cache settings change and a stale version is refused; every change needs the header; a team makes, replaces and revokes its own keys, cannot touch another team's, and revoking its session's key signs it out |
| Full Python suite | 937 passed. Ruff, format and mypy strict clean |
| Web | Type check and lint clean |
| `scripts\e2e.ps1 -BaseUrl http://127.0.0.1:8090` | 27 of 28. The new editing test passed: a client makes a key that works, lowers its budget, is refused a budget above the administrator's in words, and revokes the key; axe WCAG AA found nothing. The one failure is the traces fallback test, which needs `TOMATO_EVAL_ENABLED=true`, as before |
| Browser, by hand | Checked the screenshot of the Keys and Settings sections. The refusal first showed `monthly_budget_inr can be at most 50.00000000`; it now names the limit in words and rounds the amount, with a test |

### CI

[Run 51309742059](https://github.com/eshakar/Tomato/actions/runs/51309742059) on commit `84dbbc1`: all four jobs passed. On Linux, 937 tests passed, including migration 0013 and the 11 dashboard tests; this is also the full Python run on the final code, after the wording fix. The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on. The browser tests passed 28 of 28, including the editing test and the traces fallback test. CI uses fixtures only.

The next run, [51314143106](https://github.com/eshakar/Tomato/actions/runs/51314143106) on `0e43eab`, which changed only this file, failed 1 of 937: `tests/test_health.py::test_status_is_ok_only_when_every_process_reports` saw the control service as failed just after it had reported ready. The test sent heartbeats every 0.1 s, and a heartbeat expires after three missed beats, so one beat late by 0.3 s on a busy runner made a ready service read as failed. No test waits for a beat to expire, so the health tests now beat every 1 s, and a failure shows each service's reason. Locally: the health tests passed 5 runs in a row, and 45 of 45 three times alongside the dashboard, report and session tests. CI for the fix: [run 51511599813](https://github.com/eshakar/Tomato/actions/runs/51511599813) on `4ce3871` passed all four jobs: 937 tests, the evaluator walkthrough 6 of 6 with the hooks off and 73 of 73 with them on, and the browser tests 28 of 28. The old failure was intermittent, so one green run shows the fix holds there but does not prove it.

### Risks

- Anyone holding any of a team's keys can now revoke the team's other keys, change its routing and lower its limits. They still cannot raise spending past the administrator's limits or reach another team.
- After a rollback to the previous release, see the note on `team_limits` in the architecture.

## Client dashboard, 23 December 2026

The user asked for a client dashboard, for API client teams, signing in with a team API key.

### What it is

`/client` shows a team its own usage: this month's budget as a strip of spent, held and left; requests, failures, answer times, streaming and cache figures for 24 hours, 7 days or 30 days, with the console's latency chart; spending by day and by model from the ledger; recent requests (no text); its keys by prefix; and an example call. Details in [architecture](architecture.md#the-client-dashboard).

The key is checked once and never stored. The browser keeps only a 12-hour HttpOnly cookie on `/api/client`, stored as a hash in the new `client_sessions` table (migration 0012, a new table only, so the previous release is unaffected). Revoking the key or deactivating the team ends the session on the next request.

### Changed files

- New: `python-tomato/apps/control/client.py`, `python-tomato/migrations/versions/0012_client_sessions.py`, `python-tomato/tests/test_client_dashboard.py`, `web-tomato/app/client/page.tsx`, `client.tsx`, `client.module.scss`, `web-tomato/e2e/client.spec.ts`.
- Changed: `python-tomato/apps/control/app.py`, `python-tomato/shared/models.py`, `infra/routes.caddy` and `python-tomato/devtools/dev_proxy.py` (route `/api/client/*` to control), `python-tomato/tests/test_proxy_routes.py`, `web-tomato/lib/api/client.ts`, the generated `web-tomato/lib/api/control.ts` and `control.openapi.json` (additions only), README, `docs/architecture.md`, CLAUDE.md.

### Checks

| Check | Result |
|---|---|
| `tests/test_client_dashboard.py` | 7 passed: sign-in keeps only a hashed session; wrong, shadow-team and admin tokens refused; the header is required; one team sees only its own summary, series, requests, spending and keys; ranges are checked; revoking the key and deactivating the team end the session |
| Full Python suite | 933 passed. Ruff, format and mypy strict clean |
| Web | Type check and lint clean, production build passed |
| `scripts\e2e.ps1 -BaseUrl http://127.0.0.1:8090` | 25 of 26. The 2 new tests passed, including axe WCAG AA and no sideways scrolling at 375 px. The one failure is the traces fallback test, which needs `TOMATO_EVAL_ENABLED=true`, as before; it passes in CI |
| Browser, by hand | Signed in with a key of a local fixture-mode team after 8 requests: the figures, chart, spending, requests and keys matched; desktop and phone layouts checked |

### CI

[Run 51277403890](https://github.com/eshakar/Tomato/actions/runs/51277403890) on commit `ecdf447`: all four jobs passed. On Linux, 933 tests passed, including the 7 dashboard tests and migration 0012. The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on. The browser tests passed 26 of 26, including the 2 dashboard tests and the traces fallback test that needs evals switched on locally. CI uses fixtures only.

### Link from the console

Asked for afterwards. The Teams page now has **Open the client page** beside a team's API keys, and the box that shows a new key links to the client page too. A browser test makes a key on the Teams page, follows the link and signs in with that key. Locally, `scripts\e2e.ps1 -BaseUrl http://127.0.0.1:8090` passed 26 of 27; the one failure is the traces fallback test, which needs `TOMATO_EVAL_ENABLED=true`. CI: [run 51289892424](https://github.com/eshakar/Tomato/actions/runs/51289892424) on commit `cd7d9e1` passed all four jobs: 933 tests, the evaluator walkthrough 6 of 6 with the hooks off and 73 of 73 with them on, and the browser tests 27 of 27, including this one.

### Risks

- A leaked key also opens its team's dashboard for 12 hours, or until the key is revoked. The dashboard shows figures only, no text, and can change nothing.
- Expired sessions are deleted when someone signs in. Nothing else cleans them up, which is harmless at this size.

## Live provider checks, 23 December 2026

The user asked for the live checks. They ran on the local native stack with `TOMATO_PROVIDER_MODE=real` and `TOMATO_EVAL_ENABLED=true`, set for those runs only; `.env` is unchanged. The keys came from `.env` and were never printed. These are the first live calls to Groq and Gemini. Afterwards the stack went back to fixture mode.

### Results

| Check | Result |
|---|---|
| `scripts\sdk.ps1 -Live` (both providers) | 22 of 22 in real mode. Covers: plain chat; unknown model name; streams with and without a usage chunk; streamed tool arguments; two-turn tool exchanges; structured output, plain and streamed; early close; wrong key; unsupported option |
| `scripts\refunds.ps1 -Live`, `TOMATO_REFUND_MODEL=openai/gpt-oss-20b` | Passed, 8 checks. The eligible order waited for confirmation; two confirmations made one refund; the late order was denied; the unclear request prepared nothing; the hostile note changed nothing; strangers saw nothing; every model call had its trace. Groq answered the first two conversations. In the last two, Groq returned 429 (rate limited) and the gateway fell back to Gemini, as the traces show |
| `scripts\refunds.ps1 -Live`, `TOMATO_REFUND_MODEL=gemini-3.5-flash-lite` | Passed, 8 checks. Every model call answered by Gemini |
| `scripts\evals.ps1 -Live -BudgetInr 15` | 96 calls, estimated at most INR 14.6445, recorded INR 0.562659. Accuracy and coverage: v1 on gpt-oss-20b 62.5% and 70.8%; v1 on gemini-3.5-flash-lite 83.3% and 91.7%; v2 on gpt-oss-20b 50.0% and 58.3%; v2 on gemini-3.5-flash-lite 95.8% and 100.0%. **19 cases failed with `all_providers_unavailable`, 17 of them on Groq.** Eval cases use only their named model, so a rate limit counts as a wrong answer, and Groq's figures understate its answers. Results are in `.local/evals/eval-real-e93ad636-….json` and `.csv` |
| `scripts\evaluate.ps1 -Hooks on -Live` | First run 69 of 73. After the fix below, 73 of 73 |

### Fixed

- **The evaluator's fallback check was too strict for real providers.** It accepted only failed attempts by the provider made to fail before the answer. Live, Groq was already the first choice, returned one 429, was retried and answered. Gemini, the provider made to fail, never answered, which is right. The rule is now `fell_back()` in `devtools/evaluator.py`, with 8 cases in `tests/test_evaluator.py`. It still fails whenever the provider made to fail is actually called or answers.
- **The refund and walkthrough demos crashed printing a real reply.** A Windows console's code page cannot show U+202F, which Groq wrote. `devtools/refund_demo.py` and `devtools/demo.py` now print UTF-8, like the other demos. The reply itself was fine.

### CI

[Run 51255163355](https://github.com/eshakar/Tomato/actions/runs/51255163355) on commit `dea6f1e`: all four jobs passed. On Linux, 924 tests passed: the earlier 916 plus the 8 new evaluator cases. With the corrected fallback rule, the evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on, in fixture mode. The console's browser tests passed 24 of 24. CI uses fixtures only; the live results above come from the local runs.

### Spending

From `usage_ledger`, `provider_mode = 'real'`, at the catalogue's prices, for everything above including the first failed runs:

| Model | Attempts | Tokens charged | INR |
|---|---|---|---|
| `gemini-3.5-flash-lite` | 114 | 26,400 | 2.244335 |
| `openai/gpt-oss-20b` | 116 | 35,375 | 0.856301 |
| `openai/gpt-oss-120b` | 35 | 9,962 | 0.573417 |
| **Total** | | | **3.674054** |

Every call settled from the usage the provider reported, with none estimated and no hold left open. So Groq does report usage at the end of a stream, which its documentation had not confirmed. These are our figures from the catalogue's prices; the providers' own billing pages have not been compared.

### Pending

- Comparing these figures with each provider's own usage page. That needs the user's provider accounts.
- Groq's rate limit on this key fails many back-to-back calls. That matters for evals, which never fall back.
- The load test and outage drills against real providers: they would send many paid calls.
- The evaluator with hooks off, which needs a stack with `TOMATO_EVAL_ENABLED=false` in real mode.
- Deployment and the public checks (Phase 12), and the Phase 13 extensions with real providers.

## Customer page, 23 December 2026

Added at the user's request, beyond the specification: `/shop`, the customer's own page for the refund agent. It shows the customer's orders, the conversation, and the confirm and decline buttons, without the console's timeline, request IDs or spending.

### What changed

- `apps/refund_agent/app.py`:
  - `POST`, `GET` and `DELETE /api/refunds/session` sign the page in and out.
  - The token goes into the `tomato_customer` cookie: HttpOnly, `SameSite=Strict`, on `/api/refunds`, ending when the customer does.
  - With the cookie, changes need the `X-Tomato-Shop` header. Bearer tokens work as before.
- `web-tomato`:
  - `app/shop/` is the page.
  - `lib/api/client.ts` adds the `shop` client.
  - The console's Refunds page now signs the same browser in when it makes a demo customer, and links to **Open the customer page**, so the token is never shown or copied.
  - The refund API types are regenerated.
- Tests: two in `tests/test_refunds.py` (sign-in, the cookie's flags, the header rule, confirming through the cookie, sign-out, expiry), and two in `web-tomato/e2e/refunds.spec.ts`. The browser tests cover opening the page from the console, the HttpOnly cookie unreadable by script, accessibility, a refund needing the customer's click, the order turning to Refunded, signing out, and a wrong code refused.
- Docs: architecture, README, demo, CLAUDE.md.

### Checks

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 166 files |
| `tests/test_refunds.py` | 29 passed |
| Full `pytest -n 6` | 916 passed, 0 failed |
| Web typecheck, lint, build | Passed |
| `scripts\e2e.ps1 -Only refunds` on the 8090 stack | 4 of 4 passed. The full suite had 23 of 24: `traces.spec.ts`'s fallback test needs `TOMATO_EVAL_ENABLED=true`, and this machine's `.env` has it off, so its `X-Tomato-Chaos` requests are not rerouted. It failed the same way when run alone, and nothing in this change touches it |
| On the 8090 stack | `contract.ps1 -Hooks off` 79 of 79, `smoke.ps1` passed, `refunds.ps1` passed (fixture replies) |

The browser test found that the order buttons' spoken names did not contain their visible text. They now read "Get help", with the item added for screen readers only.

### CI

[Run 51247450963](https://github.com/eshakar/Tomato/actions/runs/51247450963) on commit `452183a`: all four jobs passed. On Linux, 916 tests passed, the same count as locally, and both web builds include `/shop`. The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on. The console's browser tests passed 24 of 24, including the two new customer page tests and the traces fallback test, which runs with the hooks on there.

### Pending

- A real shop's own customer sign-in. The demo uses the admin-issued token.

## Phase 13 evidence: shadow traffic, 22 December 2026

Extension D. A team can opt in to copying a sample of its answered requests to a candidate model from the catalog, within a separate monthly budget. The copy goes through a bounded queue after the production answer is finished. The comparison stores only numbers: paired latency, INR from the ledger, similarity and automatic checks. The user chose another model as the candidate, and similarity plus checks as the quality measure (no extra calls). Details are in [shadow.md](shadow.md).

### What changed

- Migration `0011`:
  - `shadow_configs`, with a trigger notifying `tomato_config`.
  - `shadow_results`: numbers only, no foreign keys, like traces.
  - The team kind `shadow`.
  - The previous release keeps working: it does not read the new tables and lists teams by kind. Only opening a shadow team by its ID fails there.
- `shared/teams.py` (`TeamKind.SHADOW`), `shared/models.py`, `shared/shadow.py` (settings, paired mean and interval, cosine), `shared/config.py` (`TOMATO_SHADOW_QUEUE_SIZE`, `TOMATO_SHADOW_WORKERS`, `TOMATO_SHADOW_SCORE_CHARS`).
- Gateway:
  - `shadow.py`: the bounded queue, workers, eligibility, the read-only breaker view, a strict non-streamed call without tools, metered on the shadow team, similarity from the cache encoder, and result rows.
  - `directory.py` reads the settings without waiting.
  - `completions.py` offers each finished answer.
  - `app.py` starts the workers.
- Control: `apps/control/shadow.py` (settings, stop, report, all audited). The web types are regenerated.
- `devtools/shadow_demo.py`, `scripts\shadow-demo.ps1`, and `tests/test_shadow.py` (13 tests). `tests/conftest.py` can hold back one model's replies, and `tests/test_chat.py` sets the worker to none.
- Docs: shadow.md, README, architecture, CLAUDE.md.

### Demonstration

`scripts\shadow-demo.ps1 -BaseUrl http://127.0.0.1:8090 -Requests 30` on the local stack, fixture providers, run after the timing fix below:

- 31 requests with shadow traffic off: production p50 9.4 ms, p95 11.8 ms, measured at the client.
- Shadow on, `gemini-3.5-flash-lite`, sample 1.0, budget INR 5. 31 requests (every third streamed, one with a tool): production p50 13.6 ms, p95 17.7 ms, so p50 was +4.2 ms. Every answer came from production (`groq`).
- Report:
  - 30 answered. The one with a tool was skipped and counted (`skipped_tools: 1`), and none were dropped.
  - Paired latency difference −1.3 ms (95% −2.9 to 0.3): fixture calls take about 0 ms.
  - Fixture INR 0.030697 for production against 0.221228 for shadow, +0.00635105 per pair.
  - Similarity 0.720 on every pair (the fixtures' templated answers), refusals 0 and 0, none cut off, length ratio 1.04.
- Budget lowered to INR 0: 6 more production answers, all 200. 5 copies stopped as `over_budget`, and the first after the change reloaded the settings, so it was not copied.
- Shadow stopped, and the demo team was deactivated.

The first run timed the shadow side as the whole dispatch, ledger hold included, against production's provider call alone. That made the difference look like +6.0 ms. Both sides now time the answering provider call only. That run's production p50 went from 11.5 to 13.7 ms (+2.2 ms). Two demo teams were made and both are deactivated.

### Measured

- `offer()`: a median of 1.77 µs per call over 5 runs of 10,000 calls when queued, and 1.86 µs when dropped on a full queue. Measured on this machine, offline, with no event-loop contention.
- With every request copied, production p50 at the client rose by 2.2 ms and 4.2 ms in the two demo runs. `offer()` accounts for microseconds of that. The rest is the worker sharing the process (ledger writes, encoding). These are short fixture-mode demo runs, not `scripts\load.ps1` measurements, so they are labelled indicative only.

### Checks

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 166 files |
| `pytest -n 6` | 914 passed, 0 failed. After the timing fix, the shadow, chat, boundary, migration and experiment tests passed again (184) |
| `tests/test_shadow.py` | 13 passed, three times in a row under `-n 6`. Covers: offer never waits and a full queue drops (counted); what is never copied (cache hits, chaos, tools, same model, no text, other team kinds); sampling and opting in; a read-only breaker that hands a probe back; the paired statistics. Through a gateway: the candidate gets the same redacted messages, no tools and no stream, after the answer; a slow candidate never holds production up (one copy with the worker, one queued, two dropped); a zero shadow budget stops only shadow calls; a streamed answer is copied once it ends; ledger entries are on the shadow team. Through the platform: settings are audited and need a catalog model; the report on a known dataset with no text fields; a change reaches the gateway |
| Migration tests | Passed, including models against migrations |
| `scripts\api-types.ps1`, web typecheck and lint | Passed |
| On the 8090 stack | `contract.ps1 -Hooks off` 79 of 79, `smoke.ps1` passed, `sdk.ps1` 22 of 22 |
| Lockfile, secret scan | `uv lock --check` passed. 0 findings over 24 commits and the working tree |

### CI

[Run 51060836613](https://github.com/eshakar/Tomato/actions/runs/51060836613) on commit `fcca11b`: all four jobs passed. On Linux, 914 tests passed, the same count as locally. The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on, and the console's browser tests passed 22 of 22. The log does not name migration 0011, so this does not show on its own that Compose applied it.

### Pending

- Not measured with real providers, and not with `scripts\load.ps1`.
- No console screen for shadow traffic.
- The queue does not survive a restart, and each gateway samples on its own.

## Phase 13 evidence: A/B experiments, 22 December 2026

Extension C. A prompt's requests can be split between its versions, stably by team or by pseudonymous session. The report gives exposures, error rate, latency, cost and outcome metrics for each variant, a rollback ends the experiment at once, and the cache is split by variant. The user chose prompt versions as the variants, and caller feedback plus automatic signals as the outcomes. Details are in [experiments.md](experiments.md).

### What changed

- `shared/experiments.py`: splits, salted HMAC assignment, Wilson and Newcombe intervals.
- Migration `0010` and `shared/models.py`: `experiments` (one running per prompt, enforced by a unique index; a trigger notifies `tomato_config` on start and rollback), `request_feedback`, and five new trace columns (`experiment_id`, `variant`, `experiment_unit`, `finish_reason`, `model_refusal`). All are nullable or defaulted, so the previous release keeps working on this schema. `shared/traces.py` has the same fields.
- Gateway:
  - `prompts.py` assigns a variant when no version is asked for. An eval run's own team never takes part.
  - `directory.py` caches the running experiment, and is cleared by the notification.
  - `cache.py` adds the variant to the scope, only when there is one.
  - `completions.py` sends `X-Tomato-Experiment`, and `traces.py` records the exposure and how each answer ended.
  - `feedback.py` adds `POST /v1/tomato/feedback`.
  - `errors.py` now answers an invalid body on `/v1` with an OpenAI-shaped 400 instead of FastAPI's 422.
- `shared/prompts.py`: an optional `tomato.session`, and `use_prompt(..., session=...)`.
- Control: `apps/control/experiments.py` (start, list, show, report, rollback, all audited). The web types are regenerated.
- `devtools/ab_demo.py`, `scripts\ab-demo.ps1`, `tests/test_experiments.py` (21 tests), and docs: experiments.md, README, architecture, CLAUDE.md.

### Demonstration

`scripts\ab-demo.ps1 -BaseUrl http://127.0.0.1:8090` on the local stack, fixture providers, second run:

- Version 1's answers to three questions were cached outside any experiment before it started.
- 120 requests from 40 made-up sessions split 22 to 18 sessions. No session changed variant between its three requests.
- The first control answer to each question inside the experiment was a cache miss, although version 1's answer was cached outside it. Afterwards, control had 63 hits in 66 requests and the candidate 51 in 55: one miss per question in each variant, plus the candidate's probe question.
- All 120 made-up outcomes were accepted by `/v1/tomato/feedback`.
- The report: control 66 requests from 22 units and the candidate 55 from 19 (each count includes the probe request that waited for the start to arrive). No errors. Gateway p50 10 ms in both, p95 14 and 15 ms, nearly all cache hits. Fixture spend INR 0.003607 and 0.005453. Reported success 65% (95% interval 53% to 76%) against 94% (85% to 98%), a difference of +29.3% (+15.2% to +41.9%). **These outcomes come from a fixed seed set to 70% and 85%, so they show the report working, not a real result.**
- After the rollback, all 40 sessions got `support-reply@1` with no experiment header. The demo team was then deactivated.

The first run used account questions such as "How do I reset my password?". The cache's rules refuse those, so the cache columns showed nothing (0 hits, every request bypassed with reason `transaction`). The demo now uses general questions. Checking this needed three short-lived local teams (`cache-check`), now deactivated.

### Measured

- Assignment: 3.1 to 3.5 µs per call over 5 runs of 200,000 calls on this machine, one HMAC-SHA256. The running experiment is read from PostgreSQL once per prompt per settings-cache lifetime, then from memory.
- The split: within 1.5 points of 50% over 20,000 sessions, within 1 point of 10% for a 90/10 split, and 48% to 52% agreement between two experiments' assignments of the same sessions, as independence predicts (tests).
- The statistics reproduce Newcombe's 1998 worked example: 56/70 against 48/80 gives 0.2000 (0.0524 to 0.3339).

### Checks

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 159 files |
| `pytest -n 8` | 898 passed, 0 failed. Afterwards, only type annotations in the new test file changed, and that file passed again (21 tests) |
| `tests/test_experiments.py` | 21 passed. Covers: stability; weights; independence; refused splits and sessions; the intervals. Through the platform: variants and versions, the team-wide unit, explicit versions and plain requests untouched, trace fields, no session in a trace, rollback reaching a running gateway, refused starts including 4 simultaneous ones (1 wins), the cache split, feedback rules and the report on a known dataset (ledger holds and another team's charge left out) |
| Migration tests | Passed, including models against migrations |
| `scripts\api-types.ps1`, web typecheck and lint | Passed |
| On the 8090 stack | `contract.ps1 -Hooks off` 79 of 79, `smoke.ps1` passed, `sdk.ps1` 22 of 22 |
| Lockfile, secret scan | `uv lock --check` passed; 0 findings over 22 commits and the working tree |

### CI

[Run 51050513653](https://github.com/eshakar/Tomato/actions/runs/51050513653) on commit `3304aec`: all four jobs passed. On Linux, 898 tests passed, the same count as locally. Compose applied migration 0010 to a fresh database; the evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on, and the console's browser tests 22 of 22.

### Pending

- No console screen for experiments; the admin API and the CLI demo are the interface.
- No automatic rollback on a rising error rate.
- Not measured with real providers.

## Phase 13 evidence: MCP metrics, 22 December 2026

Extension B. A read-only MCP server answers "Which team spent the most yesterday?" in Asia/Kolkata calendar days, with a role that can only read metrics, and no prompts or SQL. Details are in [mcp.md](mcp.md).

### What changed

- `apps/metrics_mcp/`: `periods.py` (calendar days to UTC instants), `server.py` (three read-only tools and the startup role check), `__main__.py` (stdio). It imports `shared` only, and calls the control API over HTTP.
- Control API: an optional `TOMATO_METRICS_READER_TOKEN` (`shared/config.py`, which refuses one equal to the admin token), the "metrics reader" role in `apps/control/sessions.py` (GET on `/api/admin/metrics/*` and `/api/admin/role` only), and `GET /api/admin/role` in `apps/control/admin.py`. The web types are regenerated.
- Dependency: `mcp==2.4.0`, the official Python SDK, chosen by the user. No existing pinned version changed. It adds cffi, cryptography, mcp-types, pycparser, pyjwt, python-multipart, pywin32 and sse-starlette to the lockfile.
- `devtools/native_stack.py` makes `.local/metrics-reader-token` and gives it to control only. The secret scan refuses to commit that file, and a reviewed false alarm (the variable's name) is in `devtools/secret_scan_allow.txt`.
- `devtools/mcp_demo.py`, `scripts\mcp-demo.ps1`, `tests/test_metrics_mcp.py` (24 tests), and docs: mcp.md, README, architecture, CLAUDE.md, `.env.example`.

### Demonstration

`scripts\mcp-demo.ps1 -BaseUrl http://127.0.0.1:8090` on the local stack, fixture providers, which started the server over stdio as an MCP client does:

- The tools listed were `spend_by_team`, `latency_summary` and `provider_latency`, each read-only.
- "Which team spent the most yesterday?" gave: "No team was charged anything in 2026-12-21, Asia/Kolkata calendar days." The window was `2026-12-20T18:30:00Z` to `2026-12-21T18:30:00Z`, fixture. That is correct: this local database had no charges on 21 December.
- With `-Period today`, three eval run teams tied at INR 0.6268 (2026-12-22, last day not over, fixture; total INR 3.5637), and 643 requests had p50 29 ms and p95 83 ms. These are fixture replies from earlier local contract runs, not real provider figures.
- Started with the admin token, the server exited with the message that it only runs with the metrics reader token.

The question with a real top spender is covered by the tests on the real control API and a migrated database: charges at 23:59 and 00:01 IST on either side of each midnight, where only the two inside 10 June count, and "north spent the most" is the answer, in both protocol modes.

### Measured

Local, Windows, 30 calls of `spend_by_team("yesterday")` over stdio against the 8090 stack, after one start: p50 19.5 ms, p95 28.8 ms, max 104.1 ms. Starting the server, including its role check, took 1.7 s. One run, on a desktop that was also running the stack; not a load measurement.

### Checks

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 154 files |
| `pytest -n 8` | 873 passed, 0 failed. One case was added to the secret scan tests afterwards; that file then passed, 23 tests |
| `tests/test_metrics_mcp.py` | 24 passed: Kolkata boundaries, refused periods (including one that looks like SQL), settings, the reader's 403s on other admin routes and methods, the role check refusing the admin token, the tools in auto and legacy protocol modes, ties, errors, no token in any answer |
| `scripts\api-types.ps1`, web typecheck and lint | Passed; the API description test passed |
| Lockfile, secret scan | `uv lock --check` passed; 0 findings over 20 commits and the working tree |

### CI

[Run 51040843654](https://github.com/eshakar/Tomato/actions/runs/51040843654) on commit `7bd47f6`: all four jobs passed. On Linux, 874 tests passed (the 873 above plus the secret scan case added afterwards). The evaluator walkthrough passed 6 of 6 with the hooks off and 73 of 73 with them on.

### Pending

- A desktop MCP client such as Claude Desktop has not been tried; the demo uses the SDK's client.
- Compose and the deployment set no reader token, so the role is off there.

## Phase 13 evidence: Hindi redaction, 22 December 2026

Extension A, the spec's default. The Phase 12 gaps that remain (deployment, public checks, live provider checks) need the user's credentials and authorization, not code. B, C and D are not started.

### Method

- 108 synthetic cases in two sets, in [devtools/redaction_cases](../python-tomato/devtools/redaction_cases): mixed Devanagari and Latin digits, Hindi words that say what a number is, spaced phones, and benign numbers (prices, dates, times, PIN codes, OTPs, train and model numbers, score lists) that must stay. Every number is made up; the Aadhaar numbers have valid checksums unless a case tests a labelled wrong one.
- The **held-out set** (68 cases, 36 details, 32 benign) was written before any pattern changed, and was measured twice: before the change, and once after it. The **development set** (40 cases, 19 details, 21 benign) drove the changes.
- Scoring is strict: a replacement is correct only if it covers exactly the labelled characters with the right kind. A partial one still leaks digits, so it counts as a miss and a false alarm.
- `scripts\redaction.ps1` (`python -m devtools.redaction_eval`, `-Show` lists wrong cases) prints the figures. It runs offline.

### Results

| Set | Precision | Recall | Benign cases changed |
|---|---|---|---|
| Held-out, before | 77.8% (28 of 36) | 77.8% (28 of 36) | 8 of 32 |
| Held-out, after | **100% (36 of 36)** | **100% (36 of 36)** | 0 of 32 |
| Development, before | 60.0% (12 of 20) | 63.2% (12 of 19) | 8 of 21 |
| Development, after | 100% | 100% | 0 of 21 |

Before the change, held-out by group: mixed digits 13 of 13 already (digits of every script were already folded to one form). Hindi context words: recall 100% but precision 56.2%, because tracking, transaction, PNR, shipment, customer, reference and model numbers in Hindi, and "नं", were taken for phones. Spaced phones: recall 42.9% (6 of 14).

**What 100% means.** The same author wrote both sets, with the same kinds of text in mind, and 68 cases is small. It shows these patterns handle these phrasings, not that real messages will score this. Probing afterwards found one new false alarm and one partial match, both now listed in [architecture](architecture.md#personal-details): ten spaced digits after "नंबर" are taken for a phone even when "नंबर" means marks, and a spaced phone followed by more digits is only partly replaced.

### What changed

- `shared/redaction.py`: Hindi identifier words ट्रैकिंग, शिपमेंट, लेनदेन, पीएनआर, ग्राहक, संदर्भ, मॉडल and English "model"; the short "नं"; the `9876 54 3210` grouping; ten digits spaced any way (up to three separator characters) after a phone word, now including नंबर. A new `details()` gives the spans, and `Redactor.plain` uses it, so the measurement scores exactly what the gateway replaces.
- `devtools/redaction_eval.py`, `devtools/redaction_cases/`, `scripts\redaction.ps1`, `tests/test_redaction_cases.py`.
- Docs: architecture (what is redacted, and what it gets wrong), README, CLAUDE.md.

### Checks

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 148 files |
| Existing guardrail and log tests | 139 passed |
| `pytest -n 8` | 844 passed, 1 failed: `test_traces.py::test_without_redis_answers_and_billing_go_on`, a timing check (under 3 s while Redis is down), with the local stack on 8090 competing for CPU. It then passed 3 times alone and twice more with the trace and chat tests in parallel (78 passed each time) |
| `scripts\redaction.ps1` | The figures above |

### CI

[Run 51027969558](https://github.com/eshakar/Tomato/actions/runs/51027969558) on commit `5e6e8ab`: all four jobs passed. On Linux, 845 tests passed (the 838 before plus 7 new), including the trace test that failed once locally. Compose, the load measurement and the outage drills passed.

### Pending and risks

- Cached answers stored before this change can hold spaced phone numbers the old patterns missed. They match only within the same team, until they expire. The cache's rules version was not raised: it tracks question matching, not redaction.
- Still not covered: numbers in words (Hindi or English), names, addresses, and the other gaps listed in architecture.

## Provider change: Groq replaces OpenAI, 22 December 2026

At the user's request Groq replaced OpenAI as the second provider, completely: the user chose a full replacement over keeping OpenAI selectable. **No live call to Groq or Gemini has been made.**

### What changed

- `shared/providers.py`: the provider is `groq`. `GET /api/eval/providers` returns `["groq","gemini"]` and chaos takes `fail-provider=groq`. The spec's example lists `openai`; [requirements](requirements.md) and [architecture](architecture.md#decisions) record the difference.
- `shared/catalog.json`: `openai/gpt-oss-20b` and `openai/gpt-oss-120b` replace the two OpenAI models. These are Groq's only production text models; its Llama models were shut down on 16 August 2026. Figures are from Groq's models, model, prompt caching, reasoning and deprecation pages, read on 22 December. gpt-oss-20b's cached price (0.085) is derived from the stated 50% discount. Quality scores (55 and 80) and cold starts (300 and 500 ms) are operator settings.
- `apps/gateway/providers/groq.py` replaces the OpenAI adapter. It removes `messages[].name`, which Groq refuses, turns `developer` into `system`, and asks gpt-oss not to return its reasoning text.
- Settings: `GROQ_API_KEY` (and `GROQ_API_KEY_FILE`) and `TOMATO_GROQ_BASE_URL`. The refund agent refuses Groq, Gemini and OpenAI keys and hosts. Compose, deployment scripts, `.env.example`, `dev.ps1`, the console's labels and the documents follow. Old traces keep `openai` and still display as OpenAI.
- `scripts\dev.ps1`: a variable already set in the shell now wins over `.env`. Before, `$env:TOMATO_EVAL_ENABLED = 'true'` had no effect once a `.env` existed.

### Found on the way

- **Test requests reached Groq.** The tests set each provider's address with `TOMATO_OPENAI_BASE_URL`, which the rename first missed, so real-mode tests in the first run sent requests to `api.groq.com` with the tests' fake key. Groq refused them all with 401 before any model ran: at least 374, counted from the logs of failing tests only. No real key was involved and nothing was charged. The load lab had the same setting and was fixed before it ran. The tests now point both providers at a closed local port unless a test gives its own address, so a missed setting fails instead of reaching a provider.
- With Groq's prices, both Groq models are cheaper than either Gemini model for most requests, so cheapest routing tries Groq twice before Gemini. A provider failure still moves the next attempt to the other provider.
- Every model now uses tools at every reasoning effort, so the routing paths that exclude a model for those reasons, and the dropped-hint header, are tested on a modified copy of the catalogue.

### Passed

| Check | Result |
|---|---|
| Format, lint, strict types | Clean, 146 files |
| `pytest -n 8` | **838 passed** |
| Console types, lint, build | Clean; built again for the browser tests |
| Native stack, hooks on | smoke 19, public smoke 24, contract 107, evaluator 73, SDK 22, refunds 8, browser 22 of 22, all six demo steps. Evals in fixture mode; `-Live` refused on a fixture stack |
| Native stack, hooks off | smoke 19, public smoke 21, contract 79, evaluator 6 |
| Logs of both runs | No key, token, customer token, hostile note or test personal detail; no error lines |

The demo output in [demo](demo.md) is from this run. The eval comparison now costs at most INR 14.64 (it was 15.12).

### Pending

- Every live check against Groq: `scripts\sdk.ps1 -Live -Provider groq`, the refund agent and the eval matrix. Not confirmed in Groq's documentation: usage at the end of a stream and `max_completion_tokens`. Without usage a call is charged its full hold.
- Groq's rate limits for the account used. Its pages disagree (1,000 requests a minute on the models page; 10 a minute and 100 a day on the rate-limits page).
- The load test and hot-path figures were measured before the switch, with a synthetic provider.
- The health test `test_status_is_ok_only_when_every_process_reports` failed in CI runs 50993264339 and 51017075808. The second log showed why: the control API's first database check failed on the busy runner, so its first heartbeat said "not ready", and the test waited only for a heartbeat to exist. It now waits up to 15 s for one that says ready, and fails with a clear message otherwise. Passed five times in a row locally; the next CI run is the real check.

### CI

[Run 51016039957](https://github.com/eshakar/Tomato/actions/runs/51016039957) on commit `aea052f`: all four jobs passed, the first fully green run since Phase 12. On Linux with real Redis, 838 tests passed. Compose passed with secret files, both deployment configurations, smoke, contract, evaluator and public smoke.

Outage drills, first run with the provider named Groq (a synthetic stand-in, as before):

| Drill | Result |
|---|---|
| Groq slow for 30 s | All 50 answered by Gemini, first event p95 1,118 ms while the breakers opened. 20 of 50 still tried Groq first. Afterwards Groq answered 26 of 30 |
| Groq answers 429 | All 50 answered by Gemini, p95 113 ms. 10 of 50 tried Groq first. Afterwards Groq answered 26 of 30 |
| Trace worker stopped | All 100 answered, p95 148 ms. The 100 traces waited in Redis and caught up 0.6 s after the restart |
| One team's budget row locked | That team waited, p50 1,117 ms, and was answered. Other teams p95 149 ms |

In the slow drill 20 of 50 requests tried Groq before switching, against 10 of 50 with OpenAI. Breakers are per model, and both Groq models now rank ahead of Gemini, so each breaker has to open on its own. Callers were all answered, but more slowly while that happened.

## Phase 12 evidence, 22 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures or the **synthetic** load provider. **No live provider call has been made, and nothing has been deployed.**

### CI for Phase 11

[Run 50983086765](https://github.com/eshakar/Tomato/actions/runs/50983086765) on commit `25f032a`: all three jobs passed. On Linux with real Redis: 774 tests passed and all four drills passed. The load test on the shared runner (AMD EPYC, 4 logical CPUs, CPU check 43.1 ms) measured one gateway's first event overhead at p95 136.3, 260.1 and 115.6 ms rolling, and 367.8, 143.9 and 161.0 ms in bursts, with 0 errors, 1,842 calls in the ledger, 0 unsettled and 1,842 traces, all redacted. CI only reports these numbers; a shared runner is too noisy to judge speed.

### What was built

- **Deployment.** `infra/compose.deploy.yaml` and `infra/Caddyfile.deploy` add TLS with automatic certificates, the HTTP redirect and HSTS. The routes moved to `infra/routes.caddy`, shared by the local and TLS proxies. `infra/deploy/production.env.example` and `evaluator.env.example`: hooks off and on. `scripts/deploy.ps1`: secrets, check, up, status, logs, cleanup, backup, rollback, downgrade, down.
- **Database roles.** `shared/db_roles.py` and the release step `shared/migrate.py`. Services connect as `tomato_app`, without rights to change the schema, truncate, or update or delete append-only tables. A newer schema is left alone, so rollback works.
- **Secrets as files.** `NAME_FILE` settings (`shared/config.py`), Compose secrets for every credential, mounted only where needed.
- **Spending and cleanup.** The evaluator pool in `/api/admin/metrics/budgets` and on the console's overview. `python -m apps.control.cleanup` retires expired evaluator teams.
- **Public checks.** `devtools/public_check.py` (`scripts/public-smoke.ps1`) and the manual GitHub workflow `deploy-check.yml`, without secrets.
- **Credential scan.** `devtools/secret_scan.py`, and a CI job over the full history.
- **Measurements.** `devtools/hot_path_lab.py` with `devtools/hot_path_probe.py`, for the walkthrough.
- **Documents.** README rewritten; [deployment](deployment.md), [demo](demo.md) with `scripts/demo.ps1`, [walkthrough](walkthrough.md) and the [requirement map](requirements.md).

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1` | Lockfile, format, lint, strict types (Windows and Linux, 138 files), **838 tests passed**, UI lint, API types current, UI types and build |
| `scripts\smoke.ps1` | 19 of 19, hooks on and off |
| `scripts\public-smoke.ps1` against the local stack | 24 of 24 with hooks on and one stream, 21 of 21 with hooks off. The TLS, certificate, HSTS and redirect checks need an `https` address, so they have **not** run |
| `scripts\contract.ps1` | 107 of 107 with hooks on, 79 of 79 with hooks off |
| `scripts\evaluate.ps1` | 73 of 73 with hooks on, 6 of 6 with hooks off |
| `scripts\sdk.ps1`, `evals.ps1`, `refunds.ps1`, `e2e.ps1` | 22 of 22, all four cells in fixture mode, 8 of 8, 22 of 22. `evals.ps1 -Live` and `refunds.ps1 -Live` refused to run on a fixture stack, as they should |
| `scripts\demo.ps1`, all six steps | Completed in fixture mode, twice: by hand and in the cycle above |
| Native stack as `tomato_app` | Every check above ran with the services connected as the application role |
| `python -m devtools.secret_scan` | 12 commits, the tracked files and unignored new files: 0 findings |
| `deploy.ps1 -Action secrets` and `check`, on a scratch folder | Made ten secret files, kept them on a second run, refused an evaluator with hooks off and missing settings, accepted a complete one |
| `init-env.ps1` on a scratch copy | Made a new `.env`; added only the missing role password to an older one; refused a complete one |
| Service logs from both stack runs | No team key, admin token, refund key, customer token, hostile note or test personal detail; no error lines |

New tests: `test_db_roles.py`, `test_migrate.py`, `test_cleanup.py`, `test_secret_scan.py`, `test_workflows.py`, and additions to `test_config.py`, `test_compose.py` and `test_proxy_routes.py`.

### Where the time goes

`python -m devtools.hot_path_lab`, synthetic, one gateway, 50 clients, 10 s per configuration. CPU check 100.5 ms before and 90.9 ms after, about twice the Phase 11 runs, so these compare only with each other. Results and conclusions are in the [walkthrough](walkthrough.md#4-what-breaks-first-at-10). In short: with the cache on, one gateway served 92.6 requests a second, waits for a database connection reached 219 ms at p95, and 136 of 1,079 cache lookups (12.6%) gave up waiting for the encoder. With all load on one team, its lane wait reached 119 ms at p95 while pool waits stayed near zero. Trace lag stayed at 26 to 60 ms at p95.

### Found on the way and fixed

- The native proxy stand-in did not send Caddy's security headers and passed on `server: uvicorn`. It now sends the same headers, and a test reads them from `routes.caddy`.
- The public check crashed when a host could not be reached. It now fails that check and stops.
- The first cache measurement measured nothing: the load question contains an email address, so every request bypassed the cache as personal data. The lab now asks plain questions, and reports each bypass reason.

### Pending

- **Eligibility.** The brief's unlock time is not recorded. The repository was created on 2026-12-21 at 05:31:38 UTC (GitHub API). Compare it with the actual unlock time.
- **Deployment.** Two servers, two domain names, an ACME email, provider keys with provider-side spending limits, and your authorization. Steps in [deployment](deployment.md).
- After deploying: `public-smoke.ps1`, `contract.ps1` and `evaluate.ps1` against each public URL.
- CI on this phase, including the new `secrets` job and the deployment configuration checks.
- Every live check from earlier phases, including the eval matrix.

## Phase 11 evidence, 21 and 22 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures, scripted test providers or the **synthetic** load provider. **No live provider call has been made.**

### CI for Phase 10

[Run 50797323269](https://github.com/eshakar/Tomato/actions/runs/50797323269) on commit `531af97`: the web and Compose jobs passed, including the browser tests behind the real Caddy. The Python job failed in two tests, which this phase fixes:

- `test_a_complete_answer`: real-mode tests on one test worker share Redis. An earlier test's failures left OpenAI's breaker open, so Gemini answered. Reproduced by leaving the breaker open on purpose. Each test now starts without provider health.
- `test_cache_hits_and_repairs`: it asks the same question until the encoder has loaded, up to 200 times, but the team allowed 60 requests a minute. On a fast runner it got a 429. Reproduced with a limit of 1. The team now allows enough.

### Passed

| Check | Result |
|---|---|
| Lockfile, format, lint and strict types (Windows and Linux) | Clean, after every change below |
| `pytest -n 8`, after the restart and every change | 774 passed |
| `scripts\evaluate.ps1` | 73 of 73 with hooks on, 6 of 6 with hooks off. With `-Live` on a fixture stack it refuses to run |
| `scripts\smoke.ps1` | 19 of 19, with hooks on and with hooks off |
| `scripts\contract.ps1` | 107 of 107 with hooks on, 79 of 79 with hooks off |
| `scripts\sdk.ps1`, `scripts\evals.ps1`, `scripts\refunds.ps1` | 22 of 22, complete, 8 of 8, in fixture mode. With `-Live` the last two refused to run |
| `scripts\e2e.ps1` | 22 of 22 |
| `scripts\drills.ps1` | All four drills passed, ledger complete after each, last after the restart and every change |
| `scripts\load.ps1` | Every request complete, billed, traced and redacted, and ledger calls equal to provider calls in traces. Refusals at 200 streams on one gateway are reported as errors. Results in the README |
| Service logs from both stack runs | No team key, admin token, refund key, customer token or test personal detail found |

### Contract audit

`devtools/evaluator.py` knows only the public address and the contract. It runs without an admin session, and uses the admin token, if it has one, only to read traces and, with hooks off, to make a key.

| Contract | Black-box check | Also covered by |
|---|---|---|
| `POST /v1/chat/completions` in OpenAI's format, plain and streamed | `evaluate.ps1`, `sdk.ps1` with the official SDK | `test_chat.py` |
| SSE with tools: whole events, one id, arguments joined into valid JSON, `finish_reason`, `[DONE]` | `evaluate.ps1`, for `tool_choice` auto and required | `test_chat.py`, `test_load.py` |
| `model: "auto"` and any unknown name use the team's route policy | `evaluate.ps1`; `contract.ps1` for each policy | `test_routing.py` |
| `X-Tomato-Chaos: fail-provider=<name>` for every name the providers hook lists, on new requests, plain and streamed, with auto and an unknown model | `evaluate.ps1` | `test_chat.py`, `test_routing.py` |
| A cache hit cannot hide chaos | `evaluate.ps1` asks the question twice first, then with chaos | `test_cache.py` |
| The provider that answered after a fallback, from traces | `evaluate.ps1` with the admin token | `test_traces.py` |
| `POST /api/eval/team`: no body, `{}`, each field alone and all three; 200 and only `api_key`; a new team and key each time | `evaluate.ps1`, `contract.ps1` | `test_teams.py`, which also counts exactly one team and one key |
| Explicit zero budget, plain and streamed, and nonzero defaults | `evaluate.ps1`, `contract.ps1` | `test_metering.py` |
| `GET /api/eval/providers` lists the names chaos accepts | `evaluate.ps1`, `contract.ps1` | `test_teams.py` |
| 429s: 12 requests at once against an rpm of 5 get exactly 5 answers, with `Retry-After` | `evaluate.ps1` | `test_ratelimit.py` |
| Blocked topics, plain and streamed, for that team only | `evaluate.ps1` | `test_guardrails.py` |
| Isolation: rate limit, cache and topics stay within a team; team keys open no admin route | `evaluate.ps1` | `test_teams.py`, `test_cache.py` |
| Hooks off: both hooks 404 and chaos changes nothing | `evaluate.ps1 -Hooks off`, `contract.ps1 -Hooks off` | `test_teams.py`, `test_chat.py` |
| The OpenAI SDK works with no custom header | `sdk.ps1` | `test_chat.py` |

Nothing the evaluator found needed fixing. Live runs of it, which cost money, are pending.

### Speed

[README](../README.md#speed) has the results and how to repeat them. [Architecture](architecture.md#speed-and-outages) has the bottleneck, the drills and the ten-times hypothesis. In short, from the final runs: with 50 open streams, first event overhead at p95 met the 50 ms target with four gateways (29 to 32 ms). One gateway gave 42, 54 and 329 ms in three trials, so it missed. On 21 December, before the per-team connection share and the two connection changes, one gateway met it (36 to 42 ms). Fifty requests arriving at the same instant miss with any setup (83 to 94 ms with four gateways, 169 to 211 ms with one).

Before the changes below, one gateway measured 356 to 381 ms at p95 for the same rolling test.

Report endpoints, timed with `python -m devtools.report_volume` from `python-tomato`. 100 real traces were copied to fill the last day; each cell is the median of 5, in milliseconds, for all teams and then for one of ten teams:

| Traces in the last day | `/traces` | `/metrics/summary` | `/metrics/series` | `/metrics/providers` | `/metrics/spend` |
|---|---|---|---|---|---|
| 10,000 | 7 / 7 | 16 / 10 | 13 / 10 | 63 / 12 | 5 / 7 |
| 100,000 | 8 / 9 | 148 / 32 | 71 / 21 | 234 / 72 | 6 / 7 |
| 1,000,000 | 7 / 9 | 2,582 / 1,040 | 1,407 / 540 | 3,757 / 1,920 | 9 / 7 |

Listing traces and spending stay fast, because they page or read the ledger's running totals. The three figure endpoints read every trace in the range, as the Phase 07 decision expected. Up to about 100,000 a day they answer within a quarter of a second. At a million a day they take one to four seconds and would need summary tables.

### Found on the way and fixed

- The gateway opened a new provider connection for every call, because it stopped reading at `[DONE]`. Found when this computer ran out of local ports. Fixed and tested in `test_providers.py`.
- Reusing connections then made bursts slower, because httpcore's bookkeeping grows with the square of a pool's size. Measured with a probe on the pool, then fixed with eight small pools per provider. Details in [architecture](architecture.md#what-limits-one-gateway).
- The load test called requests refused before any provider call "accounting incomplete". It now compares ledger calls with the provider calls recorded in traces, and lists unsettled calls by state.
- Each ledger step was a transaction of five or six statements. Now each is one function call (migration 0009). The existing ledger tests, including 200 concurrent reservations, pass unchanged.
- The database pool closed most connections after each use. It now keeps 15.
- Recording time to first token held back the first event.
- One team's locked budget row used every connection, so other teams got 503s. A team may now use a third of them. `test_a_stuck_budget_row_does_not_stop_other_teams` failed before the fix (7.6 s) and passes after it.

### Failed, then resolved

- On 22 December this computer ran out of local ports for new connections. About 17,000 closed connections stayed in TIME_WAIT and did not expire, though Windows normally clears them after two minutes. It had been running for 7 days and had woken from sleep. About 8,600 of them were from the load lab, before the connection fix. New local connections then failed now and then (Windows errors 52 and 10048), and so did two tests, including `test_a_provider_that_cannot_be_reached_costs_nothing`, which also failed on the committed code. After a restart, the whole suite passed and every measurement above was taken again.
- In the first run of 200 streams on one gateway, after the restart, 14 calls were not settled when checked, and their states were not recorded. Two reruns, with states listed, had none.

### Pending

- ~~CI on this phase, including the first load test and drills on Linux with real Redis.~~ Passed on commit `25f032a`: [run 50983086765](https://github.com/eshakar/Tomato/actions/runs/50983086765). Details under Phase 12.
- The evaluator, load test and drills against real providers.
- 500 streams, which needs more than one computer.

## Phase 10 evidence, 21 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures. **No live provider call has been made.** The browser was Microsoft Edge, driven by Playwright.

### Passed

| Check | Result |
|---|---|
| Lockfile, format, lint and strict types (Windows and Linux) | Clean |
| `pytest -n 8` | 758 tests passed |
| `scripts\check.ps1 -Only web` | Lint, current API types, types and production build clean |
| `scripts\e2e.ps1` | 22 of 22 |
| `scripts\smoke.ps1` | 19 of 19, with hooks on and with hooks off |
| `scripts\contract.ps1` | 107 of 107 with hooks on, 79 of 79 with hooks off |
| `scripts\sdk.ps1`, `scripts\evals.ps1`, `scripts\refunds.ps1` | 22 of 22, complete, 8 of 8, all in fixture mode. With `-Live` the last two refused to run |
| Service logs from both runs | No team key, agent key, admin token, customer token or test personal detail found |

What the specification asks to verify, in `web-tomato/e2e`:

| Asked for | Evidence |
|---|---|
| Key creation | Shown once, works on the gateway, gone from the page afterwards, replaced and revoked |
| Budget edit | Saved, refused by the gateway at zero, named in the audit trail. A change made elsewhere meanwhile is not overwritten |
| Fallback trace | Opened with the keyboard. Both attempts in order, the reason, cost and ledger lines. Focus stays inside and returns to the row |
| Promotion | Preview with values, a diff before promoting, and rollback |
| Confirmed refund | Nothing is paid before the confirmation. Sending it again reports the same refund |
| 390, 768 and 1440 pixels | All eight pages: no sideways scrolling and no WCAG A or AA problem that axe can find |
| States | Loading, empty, error, stale, read-only and signed out |
| WebGL | No script with Three.js is fetched until the 3D view is asked for |
| Hydration | Any page error or console error fails a test |

Screenshots were inspected. The latency line was also viewed once with invented figures, because test traffic falls into a single period.

### Tools used

The frontend-design plugin and the dataviz skill guided the design. The two chart colours passed its colour blindness and contrast check. No React review plugin was installed.

### Found on the way and fixed

- The local stand-in for Caddy shared one cookie jar between all callers. With the new session cookie, any browser was signed in as whoever signed in last. It now keeps no cookies, and a test covers it. Caddy never had this fault.
- A page opened in a hidden tab never loaded.
- Opening a request dropped what was typed into the page behind it.
- An older success message was shown again in the next confirmation box.
- pnpm had added an exception to its minimum release age for `three` 0.188.0, published the same day. 0.187.0 is used instead, without an exception.

### Pending

- CI on this phase. It is the first run of the console in Compose, behind the real Caddy, and with Playwright's own Chromium.
- The console with real providers.
- Screen reader testing by a person. axe finds only part of what can be wrong.
- `openapi-typescript` declares support for TypeScript 5 only. It works with 6.0.3 here, with a warning on install.

## Phase 09 evidence, 21 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures or scripted providers. **No live provider call has been made.** Customers, orders and refunds are invented, and no money moves.

### Passed

| Check | Result |
|---|---|
| Lockfile, format, lint and strict types (Windows and Linux) | Clean |
| `pytest -n 8` | 745 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 107 of 107 with hooks on, 79 of 79 with hooks off, now including the refund agent |
| `scripts\sdk.ps1` | 22 of 22, fixture mode |
| `scripts\refunds.ps1` | 8 of 8, fixture mode. With `-Live` it refused to run on a fixture platform |
| `scripts\init-env.ps1`, in a scratch folder | Makes a complete `.env`, and adds only the missing key to an older one |
| Service logs from both runs | No team key, agent key, admin token, customer token, order note or test personal detail found |

What the specification asks to verify, in `tests/test_refunds.py` and `tests/test_refund_policy.py` unless noted:

| Asked for | Evidence |
|---|---|
| Fallback before a tool call | The first provider answers 503, the other one makes the tool call, and the turn completes |
| Cross-customer denial | Another customer's order, conversation and proposal look exactly like missing ones |
| Repeated confirmations | Three in a row and eight at once each make one refund. Three refunds at once cannot pass the customer's limit |
| Malicious instructions in an order note | A scripted model obeys the note completely. Nothing is prepared or refunded |
| Loop limits | A model that never stops gets 6 calls, then a person is asked. Also call, time, turn and conversation limits |
| Trace correlation | Every model call in the timeline matches a gateway trace by request id, run id and step. Also checked live through the public address |
| The agent cannot call a provider | It refuses to start with a provider key or a provider's address. With `OPENAI_BASE_URL` pointing elsewhere it still uses the gateway. `tests/test_compose.py` checks that its networks are internal |

### Found on the way and fixed

- The gateway answered 500 if a model wrote half of a Unicode character, after the call was paid for. It now escapes such text.
- The fake Redis refused connections in a burst, which made one rate limit test fail once. Its connection queue was 5 and is now 128. The limiter itself behaved as documented.

### Timing

An earlier full run had one failure: `test_without_redis_answers_and_billing_go_on` took 4.3 seconds, above its limit of 3, while other checks ran on the same machine. It passed three times alone and in the final full run. The limit was not changed.

### Pending

- ~~CI on this phase, with the first run of the new Compose job.~~ Passed on commit `77905d5`: [run 50767312542](https://github.com/eshakar/Tomato/actions/runs/50767312542).
- A real tool-call round trip through each provider. It needs both keys and permission to spend: `scripts\refunds.ps1 -Live`, once with `TOMATO_REFUND_MODEL` set to a model of each provider.
- How well a real model follows the prompt. Fixtures cannot show that.

## Phase 08 evidence, 21 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| Lockfile, format, lint and strict types (Windows and Linux) | Clean |
| `pytest -n 8` | 682 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 99 of 99 with hooks on, 71 of 71 with hooks off, now including prompts and evals |
| `scripts\sdk.ps1` | 22 of 22, fixture mode |
| `scripts\evals.ps1` | 96 fixture calls, all four cells complete. With `-Live` it refused to run on a fixture platform |
| Service logs from both runs | No team key, admin token or test personal detail found |

- `tests/test_prompts.py`: hostile values, wrong and missing variables, previews, diffs, simultaneous saves and promotions, promotion and rollback on a running gateway, a promotion in the middle of a request, cache separation, traces and the OpenAI SDK.
- `tests/test_evals.py`: a scripted comparison with known scores and costs in all four cells, a provider that is down without a stand-in, retries, budgets, cancellation, repeated requests, a stopped worker, a lost lease, and a worker process that is killed halfway.

The fixture scores are made-up answers, so they are not reported here as results.

### Pending

- ~~CI on this phase.~~ Passed on commit `bd69dae`: [run 50755356943](https://github.com/eshakar/Tomato/actions/runs/50755356943).
- The live comparison. At the prices in the catalogue, its 96 calls can cost at most INR 15.12 if none is retried. It needs both provider keys and a chosen budget.

## Phase 07 evidence, 21 December 2026

Same machine. PostgreSQL is real and Redis is the labelled fake. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 604 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 88 of 88 with hooks on, 60 of 60 with hooks off, now including traces |
| `scripts\sdk.ps1` | 22 of 22, fixture mode |
| Service logs from both runs | No team key, admin token or test personal detail found |

- `tests/test_traces.py`: every way a request can end, a failed stream, duplicate events, poison entries, a crashed and a stopped worker, a database outage, a full buffer, a full stream, a trace outage with rate limits still shared, and a complete Redis outage.
- `tests/test_reports.py`: percentiles, rates, paging, filters, provider health and ledger spending on a fixed dataset with known answers.
- Recording and queueing one trace took 27 microseconds (median) and 176 (99th percentile) over 20,000 runs. The example trace was 1,283 bytes.

### Found on the way and fixed

- Answers to unexpected errors (500) had no `X-Request-Id`.
- During an outage the batch being sent kept growing past the buffer's limit.

### Pending

- ~~CI on this phase.~~ Passed on commit `9d4e982`, including the stream and worker tests on real Redis: [run 50750390194](https://github.com/eshakar/Tomato/actions/runs/50750390194).
- ~~Speed of the report endpoints with many traces.~~ Measured in Phase 11.

## Phase 06 evidence, 21 December 2026

Same machine. The encoder and pgvector are real. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 555 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 76 of 76 with hooks on, 49 of 49 with hooks off, now including the cache |
| `scripts\sdk.ps1` | 22 of 22, fixture mode |
| Service logs from both runs | No team key, admin token or test personal detail found |

- `tests/test_cache.py`, over HTTP: paraphrase hits as JSON and as streams, expiry, changed thresholds, two teams, opposite questions, changed amounts, system prompts and models, eight questions missing at once, chaos, and a slow, missing or broken cache.
- `tests/test_questions.py`: the 110 labelled pairs. No false hits. 21 of 25 paraphrases found in the tuning set and 16 of 20 in the held-out set.
- The measurements behind the 0.85 default and the exact search are in [architecture.md](architecture.md#measurements).

### Found on the way and fixed

- The rules first treated "What do cats have?" as "What are cats?", and let "What time is it?" into the cache.

### Pending

- CI has since passed on this phase, including the image with the encoder inside: [run 50746730485](https://github.com/eshakar/Tomato/actions/runs/50746730485).
- Hit rates and false hits on real traffic.

## Phase 05 evidence, 21 December 2026

Same machine. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 470 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 61 of 61 with hooks on, 34 of 34 with hooks off, now including limits |
| `scripts\sdk.ps1` | 22 of 22, fixture mode |
| Service logs from both runs | No team key, admin token or test personal detail found |

- `tests/test_billing.py`, on real PostgreSQL: 40 reservations racing for the last 3 rupees, one settlement out of 15 competing closes, month boundaries, zero budget, dead gateways, the evaluator teams' shared budget, and the worked example. After every test the running totals are compared with the ledger.
- `tests/test_metering.py`, over HTTP with a scripted provider: billing from the provider's counts for streams and complete replies, fallbacks, repairs, clients that leave, missing usage, a failing database, and two keys sharing one budget.
- `tests/test_ratelimit.py`: the rolling window, with Redis and without it.

One-off measurement on this machine with embedded PostgreSQL: with one caller, reserving took 3.5 ms and settling 2.9 ms (medians). Ten callers on one team managed about 200 calls a second.

### Found on the way and fixed

- Copying a request kept the size of the old text, so a repair would have reserved too little.
- A client that left just before a stream started could leave the provider's connection open.

### Pending

- Live provider checks, now also comparing our cost with a provider's own usage page.
- ~~CI on this phase.~~ Passed on commit `64bee6a`: [run 50743885220](https://github.com/eshakar/Tomato/actions/runs/50743885220), including the rate limit scripts on real Redis.
- Whether OpenAI bills requests that end in an error or are cancelled. We assume errors are free and cancelled calls may not be.

## Phase 04 evidence, 21 December 2026

Same machine. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 409 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 50 of 50 with hooks on, 25 of 25 with hooks off, now including guardrails |
| `scripts\sdk.ps1` | 22 of 22, fixture mode, now including parsed structured output |
| Service logs from both runs | No team key, admin token or test personal detail found |

- `tests/test_guardrails.py`: what is and is not redacted, including every pair of details side by side, blocked paraphrases, harmless near-matches, and hostile text and schemas.
- `tests/test_chat.py`: made-up personal details never reach a recording provider or the log, valid first replies, repair, failed repair, and no invalid text in streams.

One-off measurements on this machine: 4,000 random Indian mobile numbers in six formats were all redacted. Redaction took about 0.3 ms for 1,000 characters and 1.3 s for 4 million.

### Found by the tests and fixed

- An Aadhaar number written right after a phone number was taken for part of a card number and passed through.
- A rejected partial match could hide the start of a real phone number.

### Pending

- Live provider checks, now also covering how each provider follows a schema.
- ~~CI on this phase.~~ Passed on commit `e164c5b`: [run 50741572422](https://github.com/eshakar/Tomato/actions/runs/50741572422), including the changed proxy logging.
- There is no cache or trace store yet. Phases 06 and 07 must repeat the personal data checks on them.
- The topic lists and near-matches were written by hand, not taken from real traffic.

## Phase 03 evidence, 21 December 2026

Same machine. Provider replies came from fixtures or scripted providers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 256 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 45 of 45 with hooks on, 20 of 20 with hooks off, now including routing and chaos |
| `scripts\sdk.ps1` | 18 of 18, fixture mode |

`python-tomato/tests/test_routing.py` uses a controlled clock and scripted providers for each strategy, each failure class, both chaos directions, all-down 503, 20 simultaneous probes, recovery, reopening, lost probes, backoff, `Retry-After`, deadlines and loss of Redis. `test_chat.py` repeats the main cases over real connections and checks that text is never repeated.

### Settings that are not measurements

- Quality scores and starting speeds. See `assumptions` in `python-tomato/shared/catalog.json`.
- The exchange rate, 92.213 rupees per dollar, is the 15 December reference rate as republished by [CEIC](https://www.ceicdata.com/en/india/foreign-exchange-rate-reserve-bank-of-india/foreign-exchange-rate-rbi-reference-rate-us-dollars). It does not change the ranking, because it applies to every model.

### Pending

- Live provider checks, as in Phase 02. Real outage behaviour, such as how each provider signals overload, is not yet observed.
- ~~CI on this phase.~~ Passed on commit `fb829c3`: [run 50738987393](https://github.com/eshakar/Tomato/actions/runs/50738987393), including the breaker tests on real Redis.
- Real mode still has no spending limit until Phase 05, and fallbacks can add cost.

## Phase 02 evidence, 21 December 2026

Same machine. All provider replies came from fixtures or scripted test servers. **No live provider call has been made.**

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint, and strict types for Windows and Linux clean; 209 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1` | 32 of 32 with hooks on, 15 of 15 with hooks off |
| `scripts\sdk.ps1` | 18 of 18 with OpenAI Python SDK 3.74.1 against the public `/v1`, fixture mode |
| Service logs from both runs | No team key or admin token found |

`scripts\sdk.ps1` runs these for each provider: plain chat, unknown model name, several chunks with usage, no usage unless requested, streamed tool arguments, a two-turn tool exchange, the same exchange from a client that drops Gemini's signature, and closing a stream early. It also checks a wrong key and an unsupported option.

`python-tomato/tests/test_chat.py` proves over real connections that the provider call stops when a client leaves, before or during output, and when the deadline passes.

### First CI run, on the Phase 01 commit

[Run 50736050004](https://github.com/eshakar/Tomato/actions/runs/50736050004): the `web` and `compose` jobs passed. `compose` covers both image builds, `caddy validate`, and the smoke and contract checks on real PostgreSQL and Redis, which had been pending since Phase 00. The `python` job failed on a type error that only appears on Linux. It is fixed, and `check.ps1` now checks types for both systems.

### Pending

- `scripts\sdk.ps1 -Live` for OpenAI and for Gemini. Needs both keys and costs money.
- ~~CI on this phase's code.~~ Passed on commit `5995bdc`: [run 50737777149](https://github.com/eshakar/Tomato/actions/runs/50737777149), including the backend tests on real Redis and the SDK checks through the real Caddy.

### Known risks

- Provider behaviour comes from documentation, not observation. The live checks may show differences, most likely in Gemini tool calls or the OpenAI options removed as a precaution.
- Real mode has no spending limit until Phase 05.

## Phase 01 evidence, 21 December 2026

Same machine, still without Docker.

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 121 tests passed |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| `scripts\smoke.ps1` | 18 of 18, with hooks on and with hooks off |
| `scripts\contract.ps1 -Hooks on` | 32 of 32 through the public origin |
| `scripts\contract.ps1 -Hooks off` | 15 of 15 after a restart on the same data |
| Service logs from both runs | No team key or admin token found |

The acceptance list maps to tests in `python-tomato/tests/test_teams.py`: no body, empty and partial creation, zero budget, default route, revoked and invalid keys, cross-team isolation, disabled hooks, exact JSON keys and immediate use of a new key. It also covers a lost notification connection and a change that lands during a read.

### Pending

- Everything listed as pending under Phase 00, plus the contract checks against Compose. CI is set up to run both.
- Limits are stored only. Enforcement comes with routing (03), blocked topics (04), RPM and budgets (05) and cache (06).
- ~~Phase 05 must cap total spending by evaluator teams, because the hook honours any requested budget.~~ Done in Phase 05.

## Phase 00 evidence, 21 December 2026

Machine: Windows 11, Python 3.12.10, Node.js 24.19.0. Docker and WSL are not installed.

### Passed

| Check | Result |
|---|---|
| `scripts\check.ps1 -Only python` | Lockfile, format, lint and strict types clean; 58 tests passed in 25.57 s |
| `scripts\check.ps1 -Only web` | Lint, types and production build clean |
| Migrations on an empty database | Up, down, up, repeated up; cosine distance query works (embedded PostgreSQL with pgvector) |
| `scripts\smoke.ps1` on a new data folder | All 17 checks passed through the public origin |
| Crash of the trace consumer | `/api/health` returned 503 and named it; the page showed it as down |
| Graceful shutdown | All five services closed cleanly, no forced kills, 1.7 s |
| Status page | No horizontal overflow at 390 and 768 px; 1440 px inspected by screenshot |
| `scripts\init-env.ps1` | Generates two 48-character passwords; refuses to overwrite |

### Found and fixed

- The development proxy added its own `Accept-Encoding` header, so clients received compressed pages they had not asked for. Covered by a regression test.
- The status page overflowed at 768 px.

### Pending at the time: needs Docker or a GitHub push

The first CI run has since covered most of these. See Phase 02.

- `scripts\compose.ps1 config --quiet`
- `caddy validate` on `infra/Caddyfile`, and SSE flushing through the real Caddy
- Both image builds, and `scripts\compose.ps1 up --build --wait` followed by `scripts\smoke.ps1`
- Every check against real Redis. Native runs use fakeredis.
- The CI workflow itself

### Known risks

- If `scripts\dev.ps1` is force-killed instead of stopped with Ctrl+C, the embedded PostgreSQL keeps running. Starting again on top of that leftover server has not been tested.
- Compose uses one PostgreSQL superuser for migrations and services. Split the roles in Phase 12.
