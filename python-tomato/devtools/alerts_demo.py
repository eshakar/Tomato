"""Runs spend alerts end to end against a running local platform, as a team would:

1. starts a webhook receiver on this machine, which checks every signature;
2. for a few fresh teams, sets the budget to about ten requests and an alert at 50%, sends
   requests one at a time until the ledger shows the crossing, and measures the time from
   then until the alert arrives;
3. for one more team, sets an alert at 100% and sends many requests at once across its budget,
   then counts how many were refused and how many alerts arrived (expected: exactly one);
4. deactivates the demo teams.

    python -m devtools.alerts_demo [--base-url http://127.0.0.1:8090] [--runs 5] [--burst 50]

Needs the native stack: the trace worker must reach the receiver on 127.0.0.1, which a local
environment allows (TOMATO_ENV=local). With fixture providers the prices and replies are the
fixtures', so the numbers show the mechanism, labelled synthetic. The admin token comes from
TOMATO_ADMIN_TOKEN and is never printed, nor are the team keys or signing secrets.
"""

import argparse
import concurrent.futures
import hashlib
import hmac
import json
import os
import socket
import statistics
import sys
import threading
import time
from decimal import Decimal
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from starlette.responses import Response

MODEL = "openai/gpt-oss-20b"
DASHBOARD = {"X-Tomato-Client": "1"}


def serve(app: FastAPI) -> tuple[uvicorn.Server, str]:
    """Runs the receiver on a free port of this machine, in a thread."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise SystemExit("  the webhook receiver did not start")
        time.sleep(0.01)
    host, port = sock.getsockname()
    return server, f"http://{host}:{port}"


class Receiver:
    def __init__(self) -> None:
        self.app, self.got = FastAPI(), list[dict[str, Any]]()
        self.lock = threading.Lock()
        self.secrets: dict[str, str] = {}

        @self.app.post("/alerts")
        async def receive(request: Request) -> Response:
            at = time.monotonic()
            body = await request.body()
            content = json.loads(body)
            secret = self.secrets.get(content["team"]["id"], "")
            stamp = request.headers["x-tomato-timestamp"]
            mac = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256)
            good = hmac.compare_digest(
                f"sha256={mac.hexdigest()}", request.headers["x-tomato-signature"]
            )
            with self.lock:
                self.got.append({"at": at, "content": content, "signed": good})
            return Response(status_code=204)

        self.server, self.url = serve(self.app)

    def for_team(self, team_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return [hit for hit in self.got if hit["content"]["team"]["id"] == team_id]


def check(reply: httpx.Response, status: int = 200) -> Any:
    if reply.status_code != status:
        raise SystemExit(
            f"  {reply.request.method} {reply.request.url.path}: "
            f"{reply.status_code} {reply.text[:300]}"
        )
    return reply.json()


class Demo:
    def __init__(self, base: str, token: str, receiver: Receiver) -> None:
        self.base, self.receiver = base, receiver
        self.admin = httpx.Client(
            base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30
        )
        self.teams: list[str] = []

    def team(self, name: str) -> tuple[str, str]:
        config = {
            "rpm": 1000,
            "cache_enabled": False,
            "allowed_models": [MODEL],
            "monthly_budget_inr": "100",
        }
        team = check(
            self.admin.post("/api/admin/teams", json={"name": name, "config": config}), 201
        )
        self.teams.append(team["id"])
        key = check(self.admin.post(f"/api/admin/teams/{team['id']}/keys"), 201)["api_key"]
        return team["id"], key

    def spent(self, team_id: str) -> Decimal:
        budgets = check(self.admin.get("/api/admin/metrics/budgets", params={"team_id": team_id}))
        return Decimal(budgets["teams"][0]["spent_inr"])

    def ask(self, key: str, n: int) -> int:
        request = {
            "model": MODEL,
            "messages": [{"role": "user", "content": f"Question number {n}?"}],
            "max_tokens": 50,
        }
        reply = httpx.post(
            f"{self.base}/v1/chat/completions",
            json=request,
            headers={"Authorization": f"Bearer {key}"},
            timeout=60,
        )
        return reply.status_code

    def one_request_costs(self, team_id: str, key: str) -> Decimal:
        if (status := self.ask(key, 0)) != 200:
            raise SystemExit(f"  the first request answered {status}")
        deadline = time.monotonic() + 10
        while (cost := self.spent(team_id)) == 0:
            if time.monotonic() > deadline:
                raise SystemExit("  the first request's cost never reached the ledger")
            time.sleep(0.1)
        return cost

    def set_budget(self, team_id: str, budget: Decimal) -> Decimal:
        budget = budget.quantize(Decimal("0.00000001"))  # the most places a budget takes
        check(
            self.admin.patch(
                f"/api/admin/teams/{team_id}", json={"config": {"monthly_budget_inr": str(budget)}}
            )
        )
        return budget

    def alerts(self, team_id: str, key: str, thresholds: list[int]) -> None:
        client = httpx.Client(base_url=self.base, timeout=30)
        check(client.post("/api/client/session", json={"api_key": key}, headers=DASHBOARD))
        body = {"thresholds": thresholds, "webhook_url": f"{self.receiver.url}/alerts"}
        saved = check(client.put("/api/client/alerts", json=body, headers=DASHBOARD))
        self.receiver.secrets[team_id] = saved["secret"]
        client.close()

    def wait_for(self, team_id: str, count: int, seconds: float) -> list[dict[str, Any]]:
        deadline = time.monotonic() + seconds
        while len(got := self.receiver.for_team(team_id)) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        return got

    def close(self) -> None:
        for team_id in self.teams:
            self.admin.patch(f"/api/admin/teams/{team_id}", json={"active": False})
        print(f"\nDemo teams deactivated: {len(self.teams)}")


def crossing_run(demo: Demo, stamp: str, run: int) -> float:
    team_id, key = demo.team(f"alerts-demo-{stamp}-{run}")
    cost = demo.one_request_costs(team_id, key)
    budget = demo.set_budget(team_id, cost * 10)
    demo.alerts(team_id, key, [50])
    n = 1
    while True:
        n += 1
        status = demo.ask(key, n)
        if status != 200:
            raise SystemExit(f"  run {run}: request {n} answered {status}")
        if demo.spent(team_id) * 2 >= budget:
            crossed = time.monotonic()
            break
    got = demo.wait_for(team_id, 1, 120)
    if not got:
        raise SystemExit(f"  run {run}: no alert within 120 s")
    if len(got) != 1 or not got[0]["signed"] or got[0]["content"]["threshold_percent"] != 50:
        raise SystemExit(f"  run {run}: unexpected alerts {[hit['content'] for hit in got]}")
    return float(got[0]["at"]) - crossed


def burst_run(demo: Demo, stamp: str, burst: int) -> None:
    team_id, key = demo.team(f"alerts-demo-{stamp}-burst")
    cost = demo.one_request_costs(team_id, key)
    budget = demo.set_budget(team_id, cost * 20)
    demo.alerts(team_id, key, [100])
    with concurrent.futures.ThreadPoolExecutor(max_workers=burst) as pool:
        statuses = list(pool.map(lambda n: demo.ask(key, 1000 + n), range(burst)))
    answered, refused = statuses.count(200), statuses.count(429)
    other = len(statuses) - answered - refused
    spent = demo.spent(team_id)
    print(
        f"   {burst} requests at once: {answered} answered, "
        f"{refused} refused for the budget, {other} other"
    )
    print(f"   spent INR {spent:.4f} of a budget of INR {budget:.4f}")
    demo.wait_for(team_id, 1, 60)
    time.sleep(20)  # longer than a check interval: time for any second alert to arrive
    got = demo.receiver.for_team(team_id)
    signed = sum(hit["signed"] for hit in got)
    print(f"   alerts received for 100%: {len(got)}, correctly signed: {signed}")
    if len(got) != 1:
        raise SystemExit("  expected exactly one alert")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--burst", type=int, default=50)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        raise SystemExit("Set TOMATO_ADMIN_TOKEN, or run this through scripts\\alerts-demo.ps1")
    mode = check(httpx.get(f"{args.base_url}/api/health", timeout=10))["provider_mode"]
    print(
        f"Providers: {mode}. Synthetic runs"
        f"{' with fixture providers' if mode == 'fixture' else ''}."
    )
    receiver = Receiver()
    demo = Demo(args.base_url, token, receiver)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        print(f"\n1. Time from a crossing to its alert, {args.runs} teams, alert at 50%")
        delays = []
        for run in range(1, args.runs + 1):
            delays.append(crossing_run(demo, stamp, run))
            print(f"   run {run}: {delays[-1]:.1f} s, signature checked")
        print(
            f"   min {min(delays):.1f} s, median {statistics.median(delays):.1f} s, "
            f"max {max(delays):.1f} s"
        )
        print(f"\n2. {args.burst} requests at once across a budget, alert at 100%")
        burst_run(demo, stamp, args.burst)
    finally:
        demo.close()
        receiver.server.should_exit = True
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
