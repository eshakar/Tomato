# Progress

- [x] Phase 00: Repository and local runtime (native checks passed; Compose checks pending, see below)
- [x] Phase 01: Control API, teams and test hooks (native checks passed; same Docker and CI checks pending)
- [ ] Phase 02: OpenAI contract and two providers
- [ ] Phase 03: Routing and outage recovery
- [ ] Phase 04: Guardrails and safe output
- [ ] Phase 05: RPM, token budgets and rupee accounting
- [ ] Phase 06: Semantic cache
- [ ] Phase 07: Traces and dashboard APIs
- [ ] Phase 08: Prompt registry and asynchronous evals
- [ ] Phase 09: Refund-resolution agent
- [ ] Phase 10: Next.js operations console
- [ ] Phase 11: Contract audit and performance
- [ ] Phase 12: Deployment and evaluator walkthrough
- [ ] Phase 13: Optional extensions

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
- Phase 05 must cap total spending by evaluator teams, because the hook honours any requested budget.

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

### Pending: needs Docker or a GitHub push

None of these has run anywhere yet. The `compose` and `python` CI jobs cover them.

- `scripts\compose.ps1 config --quiet`
- `caddy validate` on `infra/Caddyfile`, and SSE flushing through the real Caddy
- Both image builds, and `scripts\compose.ps1 up --build --wait` followed by `scripts\smoke.ps1`
- Every check against real Redis. Native runs use fakeredis.
- The CI workflow itself

### Known risks

- If `scripts\dev.ps1` is force-killed instead of stopped with Ctrl+C, the embedded PostgreSQL keeps running. Starting again on top of that leftover server has not been tested.
- Compose uses one PostgreSQL superuser for migrations and services. Split the roles in Phase 12.
