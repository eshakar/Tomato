"""Where does a gateway's time go under load, and which shared resource fills up first?

    python -m devtools.hot_path_lab [--concurrency 50] [--seconds 10]

SYNTHETIC: the provider is the local stand-in from devtools.load_upstream, and Redis is the fake
one unless TOMATO_LOAD_REDIS_URL is set. One gateway, with the stopwatches of
devtools/hot_path_probe.py, serves three configurations in turn:

- spread: ten teams, cache off. The usual case.
- cache: ten teams, cache on, so every request also goes through the sentence encoder.
- one team: all requests on one team, so every ledger step waits for the same database row.

For each it prints the probe percentiles, the trace lag (from the end of a request to its trace
being stored, out of the database), the gateway's CPU and the computer's CPU check. Results are
saved in .local/load/hot-path.json. Compare runs only when their CPU checks are close.
"""

import argparse
import asyncio
import json
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from devtools.load_lab import Caller, Lab, callers, computer, open_lab, percentile

REPO = Path(__file__).resolve().parents[2]
QUESTIONS = [
    "How is a ceramic mug glazed?",
    "How should a small bakery plan a weekly rota?",
    "How are winter vegetables stored in a cold room?",
    "What matters in a cargo bike for school runs?",
    "How is a community library swap shelf set up?",
    "How is a dripping garden tap repaired?",
    "What are good books about river ecology?",
    "How should a market stall for spices be laid out?",
]
CONFIGURATIONS = (("spread", 10, False), ("cache", 10, True), ("one team", 1, False))
LAG_SQL = """
SELECT coalesce(array_agg(extract(epoch FROM stored_at - started_at) * 1000 - total_ms), '{}')
FROM request_traces WHERE started_at >= $1
"""


async def ask_until(person: Caller, deadline: float, cache: bool) -> list[tuple[int, str]]:
    seen = []
    while time.perf_counter() < deadline:
        extra: dict[str, Any] = {}
        if cache:
            # Plain questions the cache accepts. Asked again and again, so most become hits.
            question = secrets.choice(QUESTIONS)
            extra["messages"] = [{"role": "user", "content": question}]
        reply = await person.ask(**extra)
        seen.append((reply.status, reply.headers.get("x-tomato-cache", "")))
    return seen


async def probe(lab: Lab) -> dict[str, Any]:
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        result: dict[str, Any] = (await client.get(f"{lab.gateways[0]}/load/probe")).json()
    return result


async def settled(lab: Lab, limit: float = 30) -> int:
    deadline = time.monotonic() + limit
    sent = await lab.sql("SELECT count(*) FROM usage_attempts")
    while time.monotonic() < deadline:
        traces = await lab.sql("SELECT count(*) FROM request_traces")
        open_holds = await lab.sql("SELECT count(*) FROM usage_attempts WHERE state <> 'settled'")
        if traces >= sent and open_holds == 0:
            break
        await asyncio.sleep(0.2)
    return int(await lab.sql("SELECT count(*) FROM usage_attempts WHERE state <> 'settled'"))


async def configuration(
    lab: Lab, name: str, teams: int, cache: bool, options: argparse.Namespace
) -> dict[str, Any]:
    keys = await lab.teams(teams, cache_enabled=cache)
    since = await lab.sql("SELECT now()")
    async with callers(lab, keys, options.concurrency) as people:
        # A short warm-up, not counted: connections, pools and the encoder's first calls.
        warm = time.perf_counter() + 2
        await asyncio.gather(*(ask_until(person, warm, cache) for person in people))
        await settled(lab)
        await probe(lab)
        _, _, cpu_before = await lab.records()
        since = await lab.sql("SELECT now()")
        began = time.perf_counter()
        deadline = began + options.seconds
        groups = await asyncio.gather(*(ask_until(p, deadline, cache) for p in people))
        seconds = time.perf_counter() - began
        _, _, cpu_after = await lab.records()
        stopwatches = await probe(lab)
    replies = [reply for group in groups for reply in group]
    unsettled = await settled(lab)
    lags = [float(x) for x in await lab.sql(LAG_SQL, since)]
    caching: dict[str, int] = {}
    for _, header in replies:
        kind = header or "none"
        caching[kind] = caching.get(kind, 0) + 1
    return {
        "configuration": name,
        "teams": teams,
        "cache": cache,
        "concurrency": options.concurrency,
        "seconds": round(seconds, 1),
        "requests": len(replies),
        "errors": sum(status != 200 for status, _ in replies),
        "requests_per_second": round(len(replies) / seconds, 1),
        "gateway_cpu_cores": round((cpu_after - cpu_before) / seconds, 2),
        "cache_results": caching,
        "unsettled_after": unsettled,
        "stopwatches_ms": stopwatches,
        "trace_lag_ms": {
            "count": len(lags),
            "p50": round(percentile(lags, 50), 1) if lags else None,
            "p95": round(percentile(lags, 95), 1) if lags else None,
            "max": round(max(lags), 1) if lags else None,
        },
    }


def show(result: dict[str, Any]) -> None:
    print(
        f"\n{result['configuration']}: {result['requests']} requests, "
        f"{result['requests_per_second']}/s, {result['errors']} errors, "
        f"gateway CPU {result['gateway_cpu_cores']} cores, cache {result['cache_results']}, "
        f"{result['unsettled_after']} unsettled"
    )
    rows = dict(result["stopwatches_ms"]) | {"trace_lag": result["trace_lag_ms"]}
    for name, values in rows.items():
        cells = "  ".join(f"{k} {v}" for k, v in values.items())
        print(f"  {name:<15} {cells}")


async def run(options: argparse.Namespace) -> dict[str, Any]:
    about: dict[str, Any] = {
        "label": "SYNTHETIC provider, local computer; not a claim about real providers",
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "computer": computer(),
    }
    print(f"CPU check {about['computer']['cpu_check_ms']} ms", flush=True)
    results = []
    with open_lab(gateways=1, TOMATO_LOAD_PROBE="1") as lab:
        for name, teams, cache in CONFIGURATIONS:
            if options.only and name not in options.only:
                continue
            result = await configuration(lab, name, teams, cache, options)
            show(result)
            results.append(result)
    about["cpu_check_after_ms"] = computer()["cpu_check_ms"]
    print(f"\nCPU check after {about['cpu_check_after_ms']} ms")
    return {"about": about, "configurations": results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--only", nargs="+", choices=[c[0] for c in CONFIGURATIONS])
    parser.add_argument("--out", type=Path, default=REPO / ".local" / "load" / "hot-path.json")
    options = parser.parse_args()
    report = asyncio.run(run(options))
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved {options.out}")


if __name__ == "__main__":
    main()
