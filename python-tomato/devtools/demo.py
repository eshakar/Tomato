"""The five-minute demo, one step at a time, through the public address only.

    python -m devtools.demo --base-url http://127.0.0.1:8080 <step>

Steps, in order: team, outage, policy, prompts, refund, spend. Each prints what it shows: SDK
output, trace, attempts, ledger, run ids, refund rows and figures. Needs TOMATO_ADMIN_TOKEN, and
the evaluator hooks for "outage". In real mode every step but "spend" makes paid calls. The demo
team's key is kept in .local/demo.json, which Git ignores, and is never printed.
"""

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from openai import OpenAI

from devtools import refund_demo
from shared.prompts import use_prompt

STATE = Path(__file__).resolve().parents[2] / ".local" / "demo.json"
QUESTION = "What is photosynthesis?"
PARAPHRASE = "Can you explain what photosynthesis is?"


class Demo:
    def __init__(self, base_url: str, token: str) -> None:
        self.base = base_url.rstrip("/")
        self.admin = httpx.Client(
            base_url=self.base,
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
            trust_env=False,
        )
        self.token = token
        self.mode = self.admin.get("/api/health").json()["provider_mode"]
        print(
            f"Providers: {self.mode.upper()}"
            + (" (made-up answers)" if self.mode == "fixture" else "")
        )

    def call(self, method: str, path: str, **request: Any) -> Any:
        reply = self.admin.request(method, path, **request)
        if reply.is_error:
            raise SystemExit(f"{method} {path}: {reply.status_code} {reply.text[:300]}")
        return reply.json() if reply.content else None

    def new_team(self, name: str, **config: Any) -> tuple[str, str]:
        team = self.call("POST", "/api/admin/teams", json={"name": name, "config": config})["id"]
        key = self.call("POST", f"/api/admin/teams/{team}/keys")["api_key"]
        return team, key

    def client(self, key: str) -> OpenAI:
        return OpenAI(base_url=f"{self.base}/v1", api_key=key, max_retries=0)

    def trace(self, request_id: str) -> dict[str, Any]:
        """Traces are stored a moment after the reply."""
        deadline = time.monotonic() + 15
        while True:
            reply = self.admin.get(f"/api/admin/traces/{request_id}")
            if reply.status_code == 200 or time.monotonic() > deadline:
                result: dict[str, Any] = reply.json()
                return result
            time.sleep(0.3)

    def show_trace(self, request_id: str) -> None:
        trace = self.trace(request_id)
        if "request_id" not in trace:
            print(f"  trace {request_id}: not stored yet")
            return
        print(
            f"  trace {trace['request_id']}: {trace['status']} {trace['outcome']}, "
            f"strategy {trace['strategy']}, answered by {trace['provider']}/{trace['model']}, "
            f"first token {trace['first_token_ms']} ms, total {trace['total_ms']} ms, "
            f"fallback {trace['fallback']}, chaos {trace['chaos']}, cache {trace['cache_result']}"
        )
        for number, attempt in enumerate(trace["attempts"], 1):
            print(
                f"    attempt {number}: {attempt['provider']}/{attempt['model']} "
                f"{attempt['outcome']} {attempt.get('status') or ''} "
                f"{attempt.get('duration_ms')} ms"
            )
        for line in trace["ledger"]:
            print(
                f"    ledger: {line['entry']} hold {line['hold_inr']} spend {line['spend_inr']} INR"
            )

    def stream(self, key: str, question: str, **headers: str) -> str:
        with self.client(key).chat.completions.with_streaming_response.create(
            model="auto",
            messages=[{"role": "user", "content": question}],
            stream=True,
            extra_headers=headers,
        ) as response:
            request_id = response.headers["x-request-id"]
            print(f"  provider header: {response.headers.get('x-tomato-provider')}")
            print("  SDK stream: ", end="", flush=True)
            for chunk in response.parse():
                for choice in chunk.choices:
                    print(choice.delta.content or "", end="", flush=True)
            print()
        return request_id


def load_state() -> dict[str, str]:
    if not STATE.exists():
        raise SystemExit("Run the 'team' step first.")
    state: dict[str, str] = json.loads(STATE.read_text(encoding="utf-8"))
    return state


def step_team(demo: Demo) -> None:
    team, key = demo.new_team("Demo", route_strategy="cheapest", blocked_topics=["gambling"])
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"team": team, "key": key}), encoding="utf-8")
    print(f"Team {team}, route policy cheapest, one key (kept in .local, not shown)")
    request_id = demo.stream(key, "Name three herbs that grow well indoors.")
    demo.show_trace(request_id)


def step_outage(demo: Demo) -> None:
    state = load_state()
    providers = demo.call("GET", "/api/eval/providers")["providers"]
    usual = demo.trace(demo.stream(state["key"], "Name three herbs that grow well indoors."))
    preferred = usual["provider"]
    print(f"Preferred provider: {preferred}. Hooks list {providers}. Now with it forced down:")
    request_id = demo.stream(
        state["key"],
        "Name three herbs that grow well indoors.",
        **{"X-Tomato-Chaos": f"fail-provider={preferred}"},
    )
    demo.show_trace(request_id)
    print("  route decision:", json.dumps(demo.trace(request_id)["decision"]))


def step_policy(demo: Demo) -> None:
    state = load_state()
    client = demo.client(state["key"])
    print("Blocked topic (this team blocks gambling):")
    blocked = client.chat.completions.with_raw_response.create
    try:
        blocked(
            model="auto",
            messages=[{"role": "user", "content": "Which gambling sites pay out fastest?"}],
        )
    except Exception as error:  # the SDK raises on 4xx
        response = getattr(error, "response", None)
        body = response.json()["error"] if response is not None else str(error)
        print(f"  {getattr(response, 'status_code', '?')} {body}")

    print("Cache: a question, then a paraphrase, then the same question from another team:")
    for label, question, key in (
        ("first ask", QUESTION, state["key"]),
        ("paraphrase", PARAPHRASE, state["key"]),
    ):
        raw = client.with_options(api_key=key).chat.completions.with_raw_response.create(
            model="auto", messages=[{"role": "user", "content": question}]
        )
        print(f"  {label}: X-Tomato-Cache {raw.headers.get('x-tomato-cache')}")
        if label == "first ask":
            time.sleep(1.5)  # the answer is stored just after the reply
    _, other_key = demo.new_team("Demo neighbour")
    raw = demo.client(other_key).chat.completions.with_raw_response.create(
        model="auto", messages=[{"role": "user", "content": PARAPHRASE}]
    )
    print(f"  another team, paraphrase: X-Tomato-Cache {raw.headers.get('x-tomato-cache')}")

    print("Low budget: a team whose monthly budget is INR 0:")
    _, poor_key = demo.new_team("Demo no budget", monthly_budget_inr="0")
    try:
        demo.client(poor_key).chat.completions.create(
            model="auto", messages=[{"role": "user", "content": QUESTION}]
        )
    except Exception as error:
        response = getattr(error, "response", None)
        print(
            f"  {getattr(response, 'status_code', '?')} "
            f"{response.json()['error'] if response else error}"
        )

    ledger = demo.call("GET", f"/api/admin/teams/{state['team']}/ledger", params={"limit": 50})
    entries: dict[str, int] = {}
    for row in ledger:
        entries[row["entry"]] = entries.get(row["entry"], 0) + 1
    usage = demo.call("GET", f"/api/admin/teams/{state['team']}/usage")
    print(f"Demo team ledger: {entries}; spent INR {usage['spent_inr']} of {usage['budget_inr']}")


def step_prompts(demo: Demo, version: int | None = None) -> None:
    state = load_state()
    base = f"/api/admin/teams/{state['team']}"
    example = demo.call("POST", f"{base}/examples/refunds")
    models = ["openai/gpt-oss-20b", "gemini-3.5-flash-lite"]
    plan = {
        "prompt": example["prompt"],
        "prompt_versions": [1, 2],
        "models": models,
        "dataset": example["dataset"],
        "dataset_version": example["dataset_version"],
    }
    estimate = demo.call("POST", f"{base}/evals/estimate", json=plan)
    print(
        f"Comparing versions 1 and 2 of {example['prompt']} on {models}: {estimate['calls']} calls,"
    )
    print(f"  at most INR {Decimal(estimate['maximum_inr']):.4f}")
    budget = (
        {"budget_inr": str(Decimal(estimate["maximum_inr"]) * 2)} if demo.mode == "real" else {}
    )
    run = demo.call("POST", f"{base}/evals", json=plan | {"provider_mode": demo.mode} | budget)
    print(f"  run {run['id']}")
    while run["status"] in ("queued", "running"):
        time.sleep(1)
        run = demo.call("GET", f"{base}/evals/{run['id']}")
    for cell in run["cells"]:
        accuracy = "-" if cell["accuracy"] is None else f"{cell['accuracy']:.0%}"
        print(f"    version {cell['prompt_version']} on {cell['model']}: accuracy {accuracy}")
    if demo.mode == "fixture":
        print("  FIXTURE scores: made-up answers, so they mean nothing.")
    scores: dict[int, list[float]] = {}
    for cell in run["cells"]:
        scores.setdefault(cell["prompt_version"], []).append(cell["accuracy"] or 0.0)
    best = max(sorted(scores, reverse=True), key=lambda v: sum(scores[v]) / len(scores[v]))
    print(f"  best mean accuracy: version {best}")
    chosen = version or best
    prompt = demo.call("GET", f"{base}/prompts/{example['prompt']}")
    if prompt["active_version"] == chosen:
        print(f"  version {chosen} is already active; nothing to promote")
    else:
        body = {"version": chosen, "expected_active": prompt["active_version"]}
        demo.call("POST", f"{base}/prompts/{example['prompt']}/promote", json=body)
        print(f"  promoted version {chosen}; version {prompt['active_version']} was active")
    for release in demo.call("GET", f"{base}/prompts/{example['prompt']}/releases")[:3]:
        print(
            f"    release {release['id']}: {release['action']} version {release['version']} "
            f"(was {release['previous']}) by {release['actor']} at {release['at']}"
        )
    raw = demo.client(state["key"]).chat.completions.with_raw_response.create(
        model="auto",
        messages=[],
        **use_prompt(
            example["prompt"], {"request": "The kettle arrived cracked.", "order_total_inr": 900}
        ),
    )
    print(f"  next request: X-Tomato-Prompt {raw.headers.get('x-tomato-prompt')}")


def step_refund(demo: Demo) -> None:
    def check(name: str, passed: bool, seen: object = "") -> None:
        print(f"  {'PASS' if passed else 'FAIL'}  {name}" + ("" if passed else f" (saw {seen})"))

    refund_demo.run(demo.base, demo.token, check, show=True)


def step_spend(demo: Demo) -> None:
    summary = demo.call("GET", "/api/admin/metrics/summary")
    spend = demo.call("GET", "/api/admin/metrics/spend", params={"limit": 5})
    total, first = summary["total_ms"], summary["first_token_ms"]
    print(
        f"Last 24 hours: {summary['requests']} requests, {summary['ok']} ok, error rate "
        f"{summary['error_rate']}, cache hits {summary['cache_hits']}"
    )
    print(
        f"  total time p50 {total['p50']} ms, p95 {total['p95']} ms; "
        f"first token p95 {first['p95']} ms"
    )
    print(f"  spend from the ledger: INR {spend['total_inr']}")
    for team in spend["teams"]:
        print(f"    {team['team_name']}: INR {team['spend_inr']} in {team['calls']} calls")
    saved = Path(STATE.parent, "load", "streams-50-gateways-4.json")
    if saved.exists():
        report = json.loads(saved.read_text(encoding="utf-8"))
        for trial in report["trials"]:
            p95 = trial["first_event_overhead_ms"]["p95"]
            print(
                f"  load test, {trial['pattern']} trial {trial['trial']}: "
                f"first event overhead p95 {p95} ms"
            )


STEPS = {
    "team": step_team,
    "outage": step_outage,
    "policy": step_policy,
    "prompts": step_prompts,
    "refund": step_refund,
    "spend": step_spend,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("step", choices=list(STEPS))
    parser.add_argument("--version", type=int, help="prompts: promote this version, not the best")
    args = parser.parse_args()
    # Real models write characters such as U+202F that a Windows console's code page cannot show.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        print("Set TOMATO_ADMIN_TOKEN first", file=sys.stderr)
        return 2
    demo = Demo(args.base_url, token)
    if args.step == "prompts":
        step_prompts(demo, args.version)
    else:
        STEPS[args.step](demo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
