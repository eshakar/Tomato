"""Runs one A/B experiment end to end against a running platform, as a team would:

1. makes a demo team with the prompt `support-reply`: version 1 active, version 2 a candidate;
2. starts a 50/50 experiment and sends requests from made-up sessions, checking each session
   keeps its variant;
3. reports a made-up outcome for each answered request through POST /v1/tomato/feedback;
4. prints the report: exposures, errors, latency, cost, outcomes, the comparison;
5. rolls back and checks every request is back on the active version.

    python -m devtools.ab_demo [--base-url http://127.0.0.1:8080] [--sessions 40]

The outcomes are made up by a fixed seed (control succeeds about 70% of the time, the candidate
about 85%), so the comparison shows the report working, not a real result. With fixture providers
the replies, latency and prices are the fixtures' too. The admin token comes from
TOMATO_ADMIN_TOKEN and is never printed. The demo team is left in place, deactivated.
"""

import argparse
import os
import random
import statistics
import sys
import time
from typing import Any

import httpx

PROMPT = "support-reply"
# General questions, which the cache may answer. Account questions ("my password") never are.
QUESTIONS = (
    "What is the capital of France?",
    "How many days are in a leap year?",
    "What does HTTP stand for?",
)


def check(reply: httpx.Response, status: int = 200) -> Any:
    if reply.status_code != status:
        raise SystemExit(
            f"  {reply.request.method} {reply.request.url.path}: "
            f"{reply.status_code} {reply.text[:300]}"
        )
    return reply.json()


def wait(condition: Any, limit: float = 30) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        if time.monotonic() > deadline:
            raise SystemExit("  timed out")
        time.sleep(0.2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--sessions", type=int, default=40)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        raise SystemExit("Set TOMATO_ADMIN_TOKEN, or run this through scripts\\ab-demo.ps1")
    admin = httpx.Client(
        base_url=args.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )
    mode = check(httpx.get(f"{args.base_url}/api/health", timeout=10), 200)["provider_mode"]
    print(f"Providers: {mode}")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    team = check(
        admin.post("/api/admin/teams", json={"name": f"ab-demo-{stamp}", "config": {"rpm": 1000}}),
        201,
    )
    url = f"/api/admin/teams/{team['id']}"
    key = check(admin.post(f"{url}/keys"), 201)["api_key"]
    gateway = httpx.Client(
        base_url=args.base_url, headers={"Authorization": f"Bearer {key}"}, timeout=60
    )
    check(admin.post(f"{url}/prompts", json={"name": PROMPT}), 201)
    for text in ("Answer briefly.", "Answer in one short sentence, then offer one next step."):
        version = {"messages": [{"role": "system", "content": text}], "note": "demo"}
        check(admin.post(f"{url}/prompts/{PROMPT}/versions", json=version), 201)
    check(
        admin.post(f"{url}/prompts/{PROMPT}/promote", json={"version": 1, "expected_active": None})
    )
    print(f"Team ab-demo-{stamp}: prompt {PROMPT}, version 1 active, version 2 candidate")

    def ask(session: str | None, question: str, **options: Any) -> httpx.Response:
        tomato = {"prompt": PROMPT} | ({"session": session} if session else {}) | options
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": question}],
            "tomato": tomato,
        }
        return gateway.post("/v1/chat/completions", json=body)

    for question in QUESTIONS:  # stored outside any experiment, under version 1
        wait(lambda q=question: ask(None, q, version=1).headers["x-tomato-cache"].startswith("hit"))
    print("Version 1's answers are in the cache, outside any experiment")

    split = [
        {"name": "control", "version": 1, "weight": 50},
        {"name": "next-step", "version": 2, "weight": 50},
    ]
    started = check(
        admin.post(
            f"{url}/prompts/{PROMPT}/experiments", json={"name": "next-step", "variants": split}
        ),
        201,
    )
    experiment = f"{url}/prompts/{PROMPT}/experiments/{started['id']}"
    print(f"Started experiment next-step: {started['status']}, 50/50")

    # Its own question, so the first answers measured below are really the first.
    probe = "Which planet is closest to the sun?"
    wait(lambda: ask("session-probe-01", probe).headers.get("x-tomato-experiment"))
    seen: dict[str, str] = {}
    answered: list[tuple[str, str]] = []
    moved = 0
    timings: dict[str, list[float]] = {}
    firsts: dict[tuple[str, str], str] = {}
    for n in range(args.sessions):
        session = f"demo-session-{n:04d}"
        for question in QUESTIONS:
            started_at = time.perf_counter()
            reply = ask(session, question)
            elapsed = (time.perf_counter() - started_at) * 1000
            check(reply)
            arm = reply.headers["x-tomato-experiment"].split("=", 1)[1]
            moved += seen.setdefault(session, arm) != arm
            timings.setdefault(arm, []).append(elapsed)
            firsts.setdefault((arm, question), reply.headers["x-tomato-cache"].split(";")[0])
            answered.append((reply.headers["x-request-id"], arm))
    per_arm = {arm: sum(1 for a in seen.values() if a == arm) for arm in ("control", "next-step")}
    print(
        f"\n{len(answered)} requests from {args.sessions} sessions: {per_arm} sessions per variant"
    )
    print(f"Sessions that changed variant between requests: {moved}")
    control_firsts = sorted({v for (arm, _), v in firsts.items() if arm == "control"})
    print(f"First control answer to each question in the experiment: {control_firsts}")
    for arm, values in sorted(timings.items()):
        print(
            f"  {arm}: client-side p50 {statistics.median(values):.1f} ms, {len(values)} requests"
        )

    rng = random.Random(13)  # noqa: S311 - made-up outcomes, fixed so every run tells the same story
    chance = {"control": 0.70, "next-step": 0.85}
    reported = 0
    for request_id, arm in answered:
        body = {
            "request_id": request_id,
            "outcome": "success" if rng.random() < chance[arm] else "failure",
        }
        deadline = time.monotonic() + 30
        while True:  # a trace takes a moment to be stored
            reply = gateway.post("/v1/tomato/feedback", json=body)
            if reply.status_code != 404 or time.monotonic() > deadline:
                break
            time.sleep(0.3)
        check(reply)
        reported += 1
    print(f"Reported {reported} made-up outcomes through /v1/tomato/feedback")

    def full() -> bool:
        report = check(admin.get(f"{experiment}/report"))
        return sum(v["requests"] for v in report["variants"]) >= len(answered)

    wait(full)
    report = check(admin.get(f"{experiment}/report"))
    print(f"\nReport ({report['provider_mode']} providers)")
    head = (
        f"  {'variant':10} {'req':>4} {'units':>5} {'errors':>6} {'p50 ms':>7} {'p95 ms':>7} "
        f"{'INR':>10} {'hits':>4} {'success':>8} {'95% interval':>14}"
    )
    print(head)
    for v in report["variants"]:
        rate = v["feedback"]["success_rate"]
        shown = f"{rate['rate']:.0%}" if rate else "-"
        span = f"{rate['low']:.0%}-{rate['high']:.0%}" if rate else "-"
        print(
            f"  {v['name']:10} {v['requests']:>4} {v['units']:>5} {v['failed']:>6} "
            f"{v['total_ms']['p50'] or 0:>7.0f} {v['total_ms']['p95'] or 0:>7.0f} "
            f"{float(v['spend_inr']):>10.6f} {v['cache_hits']:>4} {shown:>8} {span:>14}"
        )
        if compared := v["compared_with_control"]:
            diff = compared["success_rate"]
            if diff:
                print(
                    f"  {'':10} success vs control {diff['rate']:+.1%} "
                    f"(95% interval {diff['low']:+.1%} to {diff['high']:+.1%})"
                )
    for note in report["notes"]:
        print(f"  note: {note}")

    back = check(admin.post(f"{experiment}/rollback", json={"note": "demo finished"}))
    print(f"\nRolled back: {back['status']}; requests now get version {back['active_version']}")
    wait(lambda: ask("demo-session-0000", QUESTIONS[0]).headers.get("x-tomato-experiment") is None)
    after = [ask(f"demo-session-{n:04d}", QUESTIONS[0]) for n in range(args.sessions)]
    versions = {r.headers["x-tomato-prompt"] for r in after}
    still = sum("x-tomato-experiment" in r.headers for r in after)
    print(
        f"After rollback: {len(after)} sessions -> {sorted(versions)}, "
        f"{still} still in the experiment"
    )
    check(admin.patch(url, json={"active": False}))
    print("The demo team is deactivated.")
    good = moved == 0 and still == 0 and versions == {f"{PROMPT}@1"}
    return 0 if good and control_firsts == ["miss"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
