"""How much time does the gateway itself add, with 50 streams open at once?

The provider is SYNTHETIC. Everything between the request and the provider is real: the key check,
rate limit, guardrails, routing, budget hold, settlement and trace. The answer cache is off, so
every request goes to the provider.

Two definitions, both worked out per request and only then summarised:

- First event: from the request entering the gateway to its first event leaving, minus the time
  this same request waited at the provider for its first event.
- Whole stream: from the request entering the gateway to the end of its response, minus every
  interval the provider spent waiting for this request. Overlapping intervals count once.

Two arrival patterns:

- rolling: 50 clients, each starting its next stream when the last one ends, spread over one
  stream's length. This is what 50 open streams look like in use.
- burst: 50 clients send at the same instant, wait for each other, and do it again.
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import create_async_engine

from devtools.load_lab import (
    Caller,
    Lab,
    Seen,
    callers,
    computer,
    cpu_check_ms,
    open_lab,
    percentile,
    settle,
)
from shared.billing import find_mismatches

TARGET_MS = 50


@dataclass
class Trial:
    pattern: str
    number: int
    concurrency: int
    seconds: float = 0
    samples: int = 0
    errors: list[str] = field(default_factory=list)
    most_open: int = 0
    fewest_open: int = 0
    cpu: float = 0
    # Milliseconds, one value per request.
    first: list[float] = field(default_factory=list)
    whole: list[float] = field(default_factory=list)
    client_first: list[float] = field(default_factory=list)
    client_whole: list[float] = field(default_factory=list)


def waited(intervals: list[list[float]], start: float, end: float) -> float:
    """Total length of the intervals inside [start, end], counting any overlap once."""
    total, reached = 0.0, start
    for begin, stop in sorted(intervals):
        begin, stop = max(begin, reached), min(stop, end)
        if stop > begin:
            total += stop - begin
            reached = stop
    return total


def open_at_once(spans: list[tuple[float, float]], start: float, end: float) -> tuple[int, int]:
    """The fewest and the most requests in progress at any moment between start and end."""
    changes = sorted([(begin, 1) for begin, _ in spans] + [(stop, -1) for _, stop in spans])
    now = sum(begin <= start < stop for begin, stop in spans)
    fewest = most = now
    for moment, change in changes:
        if start < moment <= end:
            now += change
            fewest, most = min(fewest, now), max(most, now)
    return fewest, most


async def rolling(people: list[Caller], seconds: float, stream_ms: float) -> Any:
    start = time.perf_counter()
    spread = stream_ms / 1000
    deadline = start + spread + seconds

    async def one(position: int, person: Caller) -> list[Seen]:
        await asyncio.sleep(spread * position / len(people))
        seen = []
        while time.perf_counter() < deadline:
            seen.append(await person.ask())
        return seen

    seen = await asyncio.gather(*(one(i, person) for i, person in enumerate(people)))
    # Only while every client was running.
    return [s for group in seen for s in group], (start + spread, deadline)


async def burst(people: list[Caller], rounds: int) -> Any:
    seen: list[Seen] = []
    for _ in range(rounds):
        gate = asyncio.Event()

        async def one(person: Caller, gate: asyncio.Event = gate) -> Seen:
            await gate.wait()
            return await person.ask()

        tasks = [asyncio.create_task(one(person)) for person in people]
        await asyncio.sleep(0.05)
        gate.set()
        seen += await asyncio.gather(*tasks)
    return seen, (float("-inf"), float("inf"))


async def run_trial(
    lab: Lab, people: list[Caller], pattern: str, number: int, options: argparse.Namespace
) -> Trial:
    trial = Trial(pattern, number, len(people))
    _, _, cpu_before = await lab.records()
    began = time.perf_counter()
    if pattern == "rolling":
        seen, window = await rolling(people, options.seconds, options.stream_ms)
    else:
        seen, window = await burst(people, options.rounds)
    trial.seconds = time.perf_counter() - began
    gateway, upstream, cpu_after = await lab.records()
    trial.cpu = (cpu_after - cpu_before) / trial.seconds
    calls: dict[str, list[dict[str, Any]]] = {}
    for record in upstream:
        calls.setdefault(record["name"], []).append(record)

    for one in seen:
        here = gateway.get(one.name)
        there = calls.get(one.name, [])
        if not one.complete(options.events):
            trial.errors.append(f"status {one.status}, {len(one.body)} bytes")
        elif here is None or len(there) != 1:
            trial.errors.append(f"{len(there)} provider calls")
        elif there[0]["leaked"]:
            trial.errors.append("personal details reached the provider")
        elif not one.headers.get("x-tomato-cache", "").startswith("bypass"):
            trial.errors.append("the cache was not off")
        elif window[0] <= here["ingress"] <= window[1]:
            call = there[0]
            moments = [one.sent, here["ingress"], call["received"], call["first"], here["first"]]
            if moments != sorted(moments):
                raise RuntimeError("the processes' clocks do not agree on this computer")
            wait = call["first"] - call["received"]
            waits = waited(call["waits"], here["ingress"], here["end"])
            trial.first.append((here["first"] - here["ingress"] - wait) * 1000)
            trial.whole.append((here["end"] - here["ingress"] - waits) * 1000)
            trial.client_first.append((one.first - one.sent) * 1000)
            trial.client_whole.append((one.end - one.sent) * 1000)
    trial.samples = len(trial.first)
    spans = [(record["ingress"], record["end"]) for record in gateway.values()]
    if pattern == "rolling":
        trial.fewest_open, trial.most_open = open_at_once(spans, *window)
    else:
        # For each round: were all of them open together at some moment?
        rounds = [seen[i : i + len(people)] for i in range(0, len(seen), len(people))]
        peaks = []
        for group in rounds:
            mine = [
                (gateway[s.name]["ingress"], gateway[s.name]["end"])
                for s in group
                if s.name in gateway
            ]
            peaks.append(open_at_once(mine, float("-inf"), float("inf"))[1])
        trial.fewest_open, trial.most_open = min(peaks), max(peaks)
    return trial


def summary(trial: Trial) -> dict[str, Any]:
    def spread(values: list[float]) -> dict[str, float]:
        if not values:
            return {}
        found = {f"p{p}": round(percentile(values, p), 1) for p in (50, 95, 99)}
        return found | {"max": round(max(values), 1)}

    return {
        "pattern": trial.pattern,
        "trial": trial.number,
        "concurrency": trial.concurrency,
        "samples": trial.samples,
        "errors": len(trial.errors),
        "open_at_once": [trial.fewest_open, trial.most_open],
        "gateway_cpu_cores": round(trial.cpu, 2),
        "first_event_overhead_ms": spread(trial.first),
        "whole_stream_overhead_ms": spread(trial.whole),
        "client_first_event_ms": spread(trial.client_first),
        "client_whole_stream_ms": spread(trial.client_whole),
    }


def show(row: dict[str, Any]) -> None:
    def cells(name: str) -> str:
        found = row[name]
        return " / ".join(f"{found.get(p, float('nan')):.1f}" for p in ("p50", "p95", "p99"))

    opened = row["open_at_once"]
    print(
        f"| {row['pattern']} | {row['trial']} | {row['samples']} | {row['errors']} "
        f"| {opened[0]}-{opened[1]} | {cells('first_event_overhead_ms')} "
        f"| {cells('whole_stream_overhead_ms')} | {cells('client_first_event_ms')} "
        f"| {row['gateway_cpu_cores']:.2f} |",
        flush=True,
    )


async def measure(lab: Lab, options: argparse.Namespace) -> tuple[list[dict[str, Any]], list[str]]:
    problems: list[str] = []
    await lab.script(first_ms=options.first_ms, gap_ms=options.gap_ms, events=options.events)
    keys = await lab.teams(options.teams)
    rows = []
    sent = 0
    async with callers(lab, keys, options.concurrency) as people:
        await lab.records()
        warm, _ = await burst(people, 2)
        warm += (await rolling(people, 2, options.stream_ms))[0]
        sent += len(warm)
        print(f"Warmed up with {len(warm)} requests, which are not counted.\n")
        print("Milliseconds are p50 / p95 / p99.\n")
        print(
            "| Pattern | Trial | Samples | Errors | Open at once | First event overhead "
            "| Whole stream overhead | Client: first event | Gateway CPU cores |"
        )
        print("|---|---|---|---|---|---|---|---|---|")
        for pattern in options.patterns:
            for number in range(1, options.trials + 1):
                trial = await run_trial(lab, people, pattern, number, options)
                sent += trial.samples
                rows.append(summary(trial))
                show(rows[-1])
                for error in sorted(set(trial.errors)):
                    problems.append(f"{pattern} {number}: {trial.errors.count(error)} x {error}")
                least = trial.fewest_open if pattern == "burst" else trial.most_open
                if least < options.concurrency:
                    problems.append(f"{pattern} {number}: only {least} streams were open at once")
    # Nothing may have been skipped to be fast.
    # The ledger also has calls outside the samples. Their traces must arrive before counting.
    calls = await lab.sql("SELECT count(*) FROM usage_attempts")
    stored, waiting = await settle(lab, max(sent, calls))
    engine = create_async_engine(lab.database)
    wrong = await find_mismatches(engine)
    await engine.dispose()
    redacted = await lab.sql("SELECT count(*) FROM request_traces WHERE redactions <> '{}'")
    # A request refused before any provider was called has a trace but no ledger entry.
    attempted = await lab.sql(
        "SELECT coalesce(sum(jsonb_array_length(attempts)), 0) FROM request_traces"
    )
    states = await lab.sql(
        "SELECT coalesce(string_agg(state || ' ' || n, ', '), '') FROM "
        "(SELECT state, count(*) AS n FROM usage_attempts WHERE state <> 'settled' "
        "GROUP BY state ORDER BY state) s"
    )
    print(
        f"\n{calls} calls in the ledger, {waiting} not settled"
        + (f" ({states})" if waiting else "")
        + f", {len(wrong)} totals that differ, {attempted} provider calls in traces. "
        f"{stored} traces stored, {redacted} with redactions."
    )
    if waiting or wrong or calls != attempted or stored < sent or redacted != stored:
        problems.append("accounting, tracing or redaction is incomplete")
    return rows, problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=8, help="of each rolling trial")
    parser.add_argument("--rounds", type=int, default=4, help="of each burst trial")
    parser.add_argument("--patterns", nargs="+", default=["rolling", "burst"])
    parser.add_argument("--teams", type=int, default=10)
    parser.add_argument("--gateways", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--first-ms", type=float, default=300)
    parser.add_argument("--gap-ms", type=float, default=25)
    parser.add_argument("--events", type=int, default=40)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true", help="fail if the target is missed")
    options = parser.parse_args()
    # A timer never fires early, so this is the shortest a stream can take.
    options.stream_ms = options.first_ms + options.gap_ms * (options.events - 1)

    with open_lab(gateways=options.gateways) as lab:
        about: dict[str, Any] = {
            "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "upstream": "SYNTHETIC, a separate local process",
            "redis": "FAKE, in memory" if lab.redis_is_fake else "real",
            "postgres": asyncio.run(lab.sql("SHOW server_version")),
            "gateways": options.gateways,
            "teams": options.teams,
            "script": {k: getattr(options, k) for k in ("first_ms", "gap_ms", "events")},
            "versions": {n: version(n) for n in ("fastapi", "uvicorn", "httpx", "sqlalchemy")},
            **computer(),
        }
        for name, value in about.items():
            print(f"{name}: {value}")
        print()
        rows, problems = asyncio.run(measure(lab, options))
        about["cpu_check_ms_after"] = cpu_check_ms()
        print(f"\ncpu_check_ms_after: {about['cpu_check_ms_after']}")
        if options.out:
            options.out.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps({"about": about, "trials": rows, "problems": problems}, indent=2)
            options.out.write_text(text + "\n", encoding="utf-8")
    print()
    met = True
    for pattern in options.patterns:
        found = [r["first_event_overhead_ms"] for r in rows if r["pattern"] == pattern]
        worst = max(values.get("p95", float("inf")) for values in found)
        met = met and worst < TARGET_MS
        verdict = "met" if worst < TARGET_MS else "MISSED"
        print(f"{pattern}: highest first event p95 of any trial is {worst:.1f} ms. ", end="")
        print(f"The target of {TARGET_MS} ms is {verdict}.")
    for problem in problems:
        print(f"PROBLEM  {problem}")
    return 1 if problems or (options.check and not met) else 0


if __name__ == "__main__":
    sys.exit(main())
