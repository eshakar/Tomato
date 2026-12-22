"""Runs shadow traffic end to end against a running platform, as a team would:

1. makes a demo team that answers on one model, with its cache off;
2. sends requests with shadow traffic off, then turns it on (a candidate model, a sample rate and
   a separate monthly budget) and sends the same requests again, some streamed, one with a tool,
   so production latency can be compared with and without it;
3. waits for the copies and prints the paired report: statuses, latency, INR from the ledger,
   similarity and checks;
4. lowers the shadow budget to zero, shows copies stopping at the limit while production answers;
5. stops shadow traffic and deactivates the team.

    python -m devtools.shadow_demo [--base-url http://127.0.0.1:8080] [--requests 30]

With fixture providers the replies, latency and prices are the fixtures', so the numbers show the
mechanism, not how the models compare. The admin token comes from TOMATO_ADMIN_TOKEN and is never
printed. The demo team is left in place, deactivated.
"""

import argparse
import os
import statistics
import sys
import time
from typing import Any

import httpx

PRODUCTION = "openai/gpt-oss-20b"
CANDIDATE = "gemini-3.5-flash-lite"
QUESTIONS = (
    "What is the capital of France?",
    "How many days are in a leap year?",
    "What does HTTP stand for?",
    "Name three primary colours.",
    "What is 12 times 12?",
    "Write me at asha.k@example.com: what is a prime number?",  # redacted before any model
)
TOOL = {
    "type": "function",
    "function": {
        "name": "issue_refund",
        "description": "Refunds an order",
        "parameters": {"type": "object", "properties": {"order": {"type": "string"}}},
    },
}


def check(reply: httpx.Response, status: int = 200) -> Any:
    if reply.status_code != status:
        raise SystemExit(
            f"  {reply.request.method} {reply.request.url.path}: "
            f"{reply.status_code} {reply.text[:300]}"
        )
    return reply.json()


def ask(gateway: httpx.Client, n: int, **body: Any) -> float:
    """Seconds until the whole production answer has arrived."""
    request = {
        "model": PRODUCTION,
        "messages": [{"role": "user", "content": QUESTIONS[n % len(QUESTIONS)] + f" ({n})"}],
        "max_tokens": 200,
    } | body
    started = time.perf_counter()
    reply = gateway.post("/v1/chat/completions", json=request)
    if reply.status_code != 200:
        raise SystemExit(f"  request {n}: {reply.status_code} {reply.text[:300]}")
    if reply.headers.get("x-tomato-provider") != "groq":
        raise SystemExit(f"  request {n} was answered by {reply.headers.get('x-tomato-provider')}")
    return time.perf_counter() - started


def round_of(gateway: httpx.Client, count: int) -> list[float]:
    took = []
    for n in range(count):
        took.append(ask(gateway, n, stream=n % 3 == 2))
    took.append(ask(gateway, count, tools=[TOOL]))  # never copied: a tool could be acted on
    return took


def settled(admin: httpx.Client, url: str, limit: float = 60) -> dict[str, Any]:
    """The report, once no new result has arrived for three seconds."""
    deadline = time.monotonic() + limit
    last, since = -1, time.monotonic()
    while True:
        report: dict[str, Any] = check(admin.get(f"{url}/shadow/report"))
        count = sum(sum(g["statuses"].values()) for g in report["groups"])
        if count != last:
            last, since = count, time.monotonic()
        elif time.monotonic() - since > 3 or time.monotonic() > deadline:
            return report
        time.sleep(0.25)


def ms(seconds: list[float]) -> str:
    ordered = sorted(seconds)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return f"p50 {statistics.median(ordered) * 1000:.1f} ms, p95 {p95 * 1000:.1f} ms"


def show(report: dict[str, Any]) -> None:
    for group in report["groups"]:
        print(f"  {group['production_model']} -> {group['shadow_model']}: {group['statuses']}")
        p, s = group["production_ms"], group["shadow_ms"]
        print(f"    production call {p['p50']} ms p50, shadow call {s['p50']} ms p50")
        if latency := group["latency_ms"]:
            print(
                f"    latency difference (shadow - production): mean {latency['mean']:+.1f} ms, "
                f"95% {fmt(latency['low'])} to {fmt(latency['high'])}, {latency['pairs']} pairs"
            )
        print(f"    INR: production {group['production_inr']}, shadow {group['shadow_inr']}")
        if cost := group["cost_inr"]:
            print(
                f"    INR difference per pair: mean {cost['mean']:+.8f}, "
                f"95% {fmt(cost['low'], 8)} to {fmt(cost['high'], 8)}"
            )
        q = group["quality"]
        print(
            f"    similarity mean {fmt(q['similarity_mean'], 3)}, "
            f"p10 {fmt(q['similarity_p10'], 3)}, "
            f"close {fmt(q['close_share'], 2)} of {q['pairs_scored']} pairs"
        )
        print(
            f"    refusals production {q['production_refusals']}, shadow {q['shadow_refusals']}; "
            f"shadow cut off {q['shadow_cut_off']}; "
            f"length ratio p50 {fmt(q['length_ratio_median'], 2)}"
        )
    print(f"  shadow spend in range: INR {report['shadow_spend_inr']}")
    print(f"  queue (all gateways): {report['queue']}")


def fmt(value: float | None, places: int = 1) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--requests", type=int, default=30)
    parser.add_argument("--sample-rate", type=float, default=1.0)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        raise SystemExit("Set TOMATO_ADMIN_TOKEN, or run this through scripts\\shadow-demo.ps1")
    admin = httpx.Client(
        base_url=args.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )
    mode = check(httpx.get(f"{args.base_url}/api/health", timeout=10))["provider_mode"]
    print(f"Providers: {mode}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    config = {"rpm": 1000, "cache_enabled": False, "allowed_models": [PRODUCTION]}
    team = check(
        admin.post("/api/admin/teams", json={"name": f"shadow-demo-{stamp}", "config": config}),
        201,
    )
    url = f"/api/admin/teams/{team['id']}"
    key = check(admin.post(f"{url}/keys"), 201)["api_key"]
    gateway = httpx.Client(
        base_url=args.base_url, headers={"Authorization": f"Bearer {key}"}, timeout=60
    )
    configured = False
    try:
        ask(gateway, 0)  # a first request, so neither round pays for a cold connection
        print(f"\n1. {args.requests + 1} requests with shadow traffic off")
        off = round_of(gateway, args.requests)
        print(f"   production: {ms(off)}")

        shadow = {"model": CANDIDATE, "sample_rate": args.sample_rate, "monthly_budget_inr": "5"}
        set_up = check(admin.put(f"{url}/shadow", json=shadow))
        configured = True
        print(
            f"\n2. Shadow on: {set_up['model']}, sample {set_up['sample_rate']}, "
            f"budget INR {set_up['monthly_budget_inr']} on its own team"
        )
        ask(gateway, 0)  # loads the plan in the background; this one is not copied
        time.sleep(1)
        on = round_of(gateway, args.requests)
        print(f"   production: {ms(on)}")
        moved = (statistics.median(on) - statistics.median(off)) * 1000
        print(f"   difference in production p50: {moved:+.1f} ms")

        print("\n3. Paired report")
        report = settled(admin, url)
        show(report)

        print("\n4. Shadow budget lowered to INR 0")
        check(admin.put(f"{url}/shadow", json=shadow | {"monthly_budget_inr": "0"}))
        time.sleep(1.5)  # the change reaches every gateway through tomato_config
        before = sum(sum(g["statuses"].values()) for g in report["groups"])
        for n in range(6):
            ask(gateway, n)
        after = settled(admin, url)
        statuses: dict[str, int] = {}
        for group in after["groups"]:
            for name, count in group["statuses"].items():
                statuses[name] = statuses.get(name, 0) + count
        print(f"   6 more production answers, all 200; results now {statuses} (was {before})")
        print("   (the first request after a change reloads the settings and is not copied)")
    finally:
        if configured:
            stopped = check(admin.delete(f"{url}/shadow"))
            print(f"\n5. Shadow stopped (enabled: {stopped['enabled']})")
        check(admin.patch(url, json={"active": False}))
        print(f"   demo team {team['id']} deactivated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
