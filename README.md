# Tomato AI Platform

An OpenAI-compatible gateway with routing, guardrails, rupee budgets, traces and evals, plus a refund agent built on it.

**Status: Phase 00 of 12.** The processes, database, proxy and status page run. No product feature exists yet: `/v1/chat/completions` returns 404. See [docs/progress.md](docs/progress.md).

## Quickstart on Windows

You need Python 3.12 and Node.js 24. Run these from the repository root.

### Without Docker

Install pinned tools into `.tools`, install dependencies and build the UI:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

Start everything, then open http://127.0.0.1:8080. Ctrl+C stops it.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

In a second terminal, check it through the public address:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
```

This mode uses a real embedded PostgreSQL with pgvector, but an in-memory **fake** Redis and a small stand-in for the Caddy proxy. It also uses ports 8101 to 8107 on loopback.

### With Docker Desktop

```powershell
powershell -ExecutionPolicy Bypass -File scripts\init-env.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 up --build --wait
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 down
```

## Checks

```powershell
powershell -ExecutionPolicy Bypass -File scripts\check.ps1
```

This runs lockfile, format, lint, type and test checks for Python, then lint, types and build for the UI. It needs no credentials. Set `TOMATO_TEST_DATABASE_URL` and `TOMATO_TEST_REDIS_URL` to test against real servers, as CI does.

## Configuration

[.env.example](.env.example) lists every setting. Invalid combinations stop a process at startup, for example real mode without both provider keys.

## Documents

- [Architecture and decisions](docs/architecture.md)
- [Progress and evidence](docs/progress.md)
- [Build specification](TOMATO_BUILD.md)
