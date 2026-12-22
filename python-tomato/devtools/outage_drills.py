"""Breaks one thing at a time under load, and reports what callers saw.

Runs in the same private lab as the load test, with the SYNTHETIC provider. The gateway's settings
are its defaults except for shorter waits, so that a drill takes seconds instead of minutes.
"""

import argparse
import asyncio
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import redis.asyncio

from devtools.load_lab import Lab, Seen, callers, open_lab, percentile, settle
from shared.catalog import load_catalog
from shared.providers import ProviderName
from shared.traces import GROUP

GROQ_MODELS = [m.id for m in load_catalog().models if m.provider is ProviderName.GROQ]
SHORTER: Any = {
    "TOMATO_PROVIDER_IDLE_TIMEOUT_SECONDS": "1",
    "TOMATO_BREAKER_OPEN_SECONDS": "3",
    "TOMATO_TRACE_CLAIM_IDLE_SECONDS": "5",
}
failures = 0


def check(name: str, passed: bool, seen: object = "") -> None:
    global failures
    failures += not passed
    print(f"PASS  {name}" if passed else f"FAIL  {name} (saw {seen})", flush=True)


def describe(label: str, seen: list[Seen]) -> str:
    waits = [(one.first - one.sent) * 1000 for one in seen]
    codes = dict(sorted(Counter(one.status for one in seen).items()))
    used = dict(Counter(one.headers.get("x-tomato-provider", "none") for one in seen))
    text = (
        f"{label}: {len(seen)} requests, status {codes}, answered by {used}, first event "
        f"p50 {percentile(waits, 50):.0f} ms, p95 {percentile(waits, 95):.0f} ms"
    )
    print(f"      {text}", flush=True)
    return text


async def load(lab: Lab, keys: list[str], people: int, each: int) -> list[Seen]:
    async with callers(lab, keys, people) as crowd:

        async def one(position: int) -> list[Seen]:
            await asyncio.sleep(position * 0.02)
            return [await crowd[position].ask() for _ in range(each)]

        groups = await asyncio.gather(*(one(i) for i in range(people)))
    return [seen for group in groups for seen in group]


def all_whole(seen: list[Seen], events: int) -> bool:
    return all(one.complete(events) for one in seen)


async def failing_provider(lab: Lab, behaviour: dict[str, Any], what: str) -> None:
    keys = await lab.teams(5)
    before = await load(lab, keys, 10, 3)
    describe("before", before)
    await lab.script(models={model: behaviour for model in GROQ_MODELS})
    during = await load(lab, keys, 10, 5)
    describe("during", during)
    check(f"{what}: every caller still gets a whole answer", all_whole(during, 10))
    others = {one.headers["x-tomato-provider"] for one in during}
    check(f"{what}: Gemini answers instead", others == {"gemini"}, others)
    _, upstream, _ = await lab.records()
    tried = sum(record["model"] in GROQ_MODELS for record in upstream[len(before) :])
    # Callers already waiting when the breaker opens each finish their own try.
    check(f"{what}: the breaker stops most calls to it", tried < len(during) / 2, tried)
    print(f"      calls that still went to Groq: {tried} for {len(during)} requests")
    await lab.script(models={})
    await asyncio.sleep(3.2)
    after = await load(lab, keys, 10, 3)
    describe("after", after)
    used = Counter(one.headers["x-tomato-provider"] for one in after)
    check(f"{what}: Groq is used again afterwards", used["groq"] >= len(after) / 2, used)


async def slow_provider(lab: Lab) -> None:
    await failing_provider(lab, {"first_ms": 30_000}, "slow provider")


async def limited_provider(lab: Lab) -> None:
    await failing_provider(lab, {"status": 429, "retry_after": 20}, "provider 429")


async def no_trace_consumer(lab: Lab) -> None:
    keys = await lab.teams(5)
    describe("before", await load(lab, keys, 10, 3))
    known = await lab.sql("SELECT count(*) FROM usage_attempts")
    stored, _ = await settle(lab, known)
    await asyncio.to_thread(lab.stop, "trace-worker")
    during = await load(lab, keys, 20, 5)
    describe("during", during)
    check("no trace consumer: every answer is whole", all_whole(during, 10))
    still = await lab.sql("SELECT count(*) FROM request_traces")
    check("no trace consumer: nothing is stored meanwhile", still == stored, still - stored)
    store = redis.asyncio.Redis.from_url(lab.redis)
    waiting = await store.xlen(lab.env["TOMATO_TRACE_STREAM"])
    taken = await store.xpending(lab.env["TOMATO_TRACE_STREAM"], GROUP)
    await store.aclose()
    print(f"      waiting in Redis: {waiting}, of which {taken['pending']} given to the old worker")
    began = time.monotonic()
    await asyncio.to_thread(lab.start_worker)
    now, _ = await settle(lab, stored + len(during))
    took = time.monotonic() - began
    print(f"      caught up {took:.1f} s after the worker was started again")
    check("no trace consumer: every trace arrives, once", now == stored + len(during), now)


async def locked_team(lab: Lab) -> None:
    """Something holds the lock on one team's budget row: a stuck query, or a manual fix."""
    [busy, *others] = await lab.teams(6)
    describe("before", await load(lab, [busy, *others], 12, 2))
    account = await lab.sql(
        "SELECT account_id FROM spend_accounts a JOIN api_keys k ON k.team_id = a.account_id "
        "WHERE k.prefix = $1",
        busy[: await lab.sql("SELECT length(prefix) FROM api_keys LIMIT 1")],
    )
    db = await asyncpg.connect(lab.database.replace("+asyncpg", "", 1))
    lock = db.transaction()
    await lock.start()
    await db.execute("SELECT 1 FROM spend_accounts WHERE account_id = $1 FOR UPDATE", account)
    crowd = asyncio.create_task(load(lab, [busy], 30, 1))
    await asyncio.sleep(0.8)
    bystanders = await load(lab, others, 10, 2)
    await lock.rollback()
    await db.close()
    stuck = await crowd
    describe("the locked team", stuck)
    describe("other teams", bystanders)
    refused = {one.status for one in stuck} <= {200, 503}
    check("locked budget row: its own callers get an answer or a 503", refused)
    slowest = max(one.first - one.sent for one in stuck)
    check("locked budget row: and within 5 seconds", slowest < 5, slowest)
    fine = all_whole(bystanders, 10)
    check("locked budget row: other teams are not refused", fine, {o.status for o in bystanders})
    after = await load(lab, [busy], 5, 2)
    describe("after", after)
    check("locked budget row: the team works again afterwards", all_whole(after, 10))


DRILLS: dict[str, Callable[[Lab], Awaitable[None]]] = {
    "slow": slow_provider,
    "429": limited_provider,
    "traces": no_trace_consumer,
    "database": locked_team,
}


async def books_balance(lab: Lab) -> None:
    left = await lab.sql(
        "SELECT count(*) FROM (SELECT team_id, sum(hold_inr) AS held, sum(spend_inr) AS spent "
        "FROM usage_ledger GROUP BY team_id) l JOIN spend_accounts a ON a.account_id = l.team_id "
        "WHERE l.held <> a.reserved_inr OR l.spent <> a.spent_inr"
    )
    check("the ledger still adds up", left == 0, left)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=list(DRILLS), nargs="+", default=list(DRILLS))
    for name in parser.parse_args().only:
        print(f"\n== {name}")
        with open_lab(**SHORTER) as lab:

            async def run(lab: Lab = lab, name: str = name) -> None:
                await lab.script(first_ms=100, gap_ms=5, events=10)
                await DRILLS[name](lab)
                await books_balance(lab)

            asyncio.run(run())
    print(f"\n{failures} drill check(s) failed" if failures else "\nDrills passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
