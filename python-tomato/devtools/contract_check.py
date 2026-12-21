"""Black-box checks of everything built so far, through the public URL only."""

import argparse
import os
import sys
import time
from typing import Any

import httpx

from devtools import refund_demo

PROBE = "/v1/tomato/probe"
CHAT = "/v1/chat/completions"
failures = 0


def check(name: str, passed: bool, seen: object = "") -> None:
    global failures
    failures += not passed
    print(f"PASS  {name}" if passed else f"FAIL  {name} (saw {seen})", flush=True)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def check_hooks_off(client: httpx.Client) -> None:
    for method, path in (("POST", "/api/eval/team"), ("GET", "/api/eval/providers")):
        status = client.request(method, path).status_code
        check(f"{method} {path} is absent", status == 404, status)


def check_hooks_on(client: httpx.Client) -> None:
    providers = client.get("/api/eval/providers")
    expected = {"providers": ["openai", "gemini"]}
    check("providers match exactly", (providers.status_code, providers.json()) == (200, expected))

    def create(**request: Any) -> dict[str, Any]:
        reply = client.post("/api/eval/team", **request)
        body = reply.json()
        label = f"team from {request or 'no body'}"
        check(
            f"{label}: 200 with only api_key",
            reply.status_code == 200 and list(body) == ["api_key"],
        )
        probe = client.get(PROBE, headers=bearer(body.get("api_key", "")))
        check(f"{label}: key works at once", probe.status_code == 200, probe.status_code)
        result: dict[str, Any] = probe.json()
        return result

    default = create()
    limits = default["config"]
    check(
        "omitted limits are nonzero",
        limits["rpm"] > 0 and float(limits["monthly_budget_inr"]) > 0,
        limits,
    )
    check("default route is set", limits["route_strategy"] == "cheapest", limits["route_strategy"])
    check("evaluator teams expire", default["key_valid_until"] is not None)
    check("empty object gives the defaults", create(json={})["config"] == limits)

    full = create(json={"rpm": 10, "budget_inr": 25, "blocked_topics": ["gambling"]})
    config = full["config"]
    check(
        "all three fields are applied",
        (config["rpm"], float(config["monthly_budget_inr"]), config["blocked_topics"])
        == (10, 25, ["gambling"]),
        config,
    )
    partial = create(json={"rpm": 3})["config"]
    check("a subset keeps other defaults", partial == limits | {"rpm": 3}, partial)
    zero = create(json={"budget_inr": 0})["config"]["monthly_budget_inr"]
    check("zero budget stays zero", float(zero) == 0, zero)
    check("each call makes a new team", default["team_id"] != full["team_id"])


def check_keys(client: httpx.Client, admin_token: str) -> None:
    for name, headers in (
        ("no key", {}),
        ("a malformed key", bearer("nonsense")),
        ("an unknown key", bearer("tmt_" + "x" * 43)),
        ("the admin token", bearer(admin_token)),
    ):
        reply = client.get(PROBE, headers=headers)
        code = reply.json().get("error", {}).get("code")
        check(f"gateway refuses {name}", (reply.status_code, code) == (401, "invalid_api_key"))
    check("admin refuses no token", client.get("/api/admin/teams").status_code == 401)

    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)
    with admin:
        created = admin.post("/api/admin/teams", json={"name": "contract check"})
        check("admin creates a team", created.status_code == 201, created.status_code)
        team = f"/api/admin/teams/{created.json()['id']}"
        issued = admin.post(f"{team}/keys").json()
        secret = issued["api_key"]
        check(
            "team key is not an admin token",
            client.get("/api/admin/teams", headers=bearer(secret)).status_code == 401,
        )
        check("new key works", client.get(PROBE, headers=bearer(secret)).status_code == 200)
        listing = admin.get(f"{team}/keys").text
        check("key is never shown again", secret not in listing and issued["prefix"] in listing)

        admin.patch(team, json={"config": {"rpm": 7}}).raise_for_status()
        wait(
            "a changed limit reaches the gateway",
            lambda: client.get(PROBE, headers=bearer(secret)).json()["config"]["rpm"] == 7,
        )

        rotated = admin.post(f"{team}/keys/{issued['id']}/rotate").json()
        wait(
            "the replaced key stops working",
            lambda: client.get(PROBE, headers=bearer(secret)).status_code == 401,
        )
        fresh = bearer(rotated["api_key"])
        check("its replacement works", client.get(PROBE, headers=fresh).status_code == 200)
        admin.delete(f"{team}/keys/{rotated['id']}").raise_for_status()
        wait(
            "a revoked key stops working",
            lambda: client.get(PROBE, headers=fresh).status_code == 401,
        )
        admin.patch(team, json={"active": False}).raise_for_status()


def chat(
    client: httpx.Client, key: str, chaos: str | None = None, **body: Any
) -> tuple[int, str, str]:
    """Status, the provider that answered, and the attempts."""
    headers = bearer(key) | ({"X-Tomato-Chaos": f"fail-provider={chaos}"} if chaos else {})
    messages = [{"role": "user", "content": "Reply with OK"}]
    reply = client.post(CHAT, headers=headers, json={"model": "auto", "messages": messages} | body)
    seen = reply.headers
    return reply.status_code, seen.get("x-tomato-provider", ""), seen.get("x-tomato-attempts", "")


def check_routing(client: httpx.Client, admin_token: str, hooks: bool) -> None:
    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)
    with admin:

        def team(**config: Any) -> str:
            body = {"name": "routing check", "config": config}
            team_id = admin.post("/api/admin/teams", json=body).raise_for_status().json()["id"]
            issued = admin.post(f"/api/admin/teams/{team_id}/keys").raise_for_status().json()
            return str(issued["api_key"])

        for strategy, first in (
            ("cheapest", "openai/gpt-6-luna"),
            ("best_quality", "openai/gpt-6.2-sol"),
        ):
            status, _, attempts = chat(client, team(route_strategy=strategy))
            check(f"{strategy} picks {first}", (status, attempts) == (200, f"{first}=ok"), attempts)
        status, _, attempts = chat(client, team(route_strategy="fastest"))
        check(
            "fastest answers at the first attempt", status == 200 and "," not in attempts, attempts
        )
        only_openai = team(allowed_models=["gpt-6-luna"])

    if not hooks:
        key = only_openai
        for chaos in ("openai", "nonsense"):
            seen = chat(client, key, chaos=chaos)
            check(f"chaos {chaos} is ignored when off", seen[:2] == (200, "openai"), seen)
        return

    names = client.get("/api/eval/providers").json()["providers"]
    models = {"openai": "gpt-6-luna", "gemini": "gemini-3.5-flash-lite"}
    for name in names:
        for stream in (False, True):
            key = client.post("/api/eval/team").json()["api_key"]
            status, provider, attempts = chat(
                client, key, chaos=name, model=models[name], stream=stream
            )
            label = f"{name} down, stream={stream}: another provider answers"
            passed = status == 200 and provider in set(names) - {name}
            check(label, passed and attempts.startswith(f"{name}/{models[name]}=chaos, "), attempts)
            after = chat(client, key, model=models[name])
            check(f"{name} is used again without the header", after[:2] == (200, name), after)
    seen = chat(client, only_openai, chaos="openai")
    check("no provider left gives 503", seen[0] == 503, seen)
    seen = chat(client, only_openai, chaos="nonsense")
    check("an unknown chaos name gives 400", seen[0] == 400, seen)


def check_guardrails(client: httpx.Client, admin_token: str) -> None:
    """The made-up personal details here must never appear in a service log."""
    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)
    with admin:
        body = {"name": "guardrail check", "config": {"blocked_topics": ["gambling"]}}
        team_id = admin.post("/api/admin/teams", json=body).raise_for_status().json()["id"]
        issued = admin.post(f"/api/admin/teams/{team_id}/keys").raise_for_status().json()
        headers = bearer(issued["api_key"])

    def ask(text: str, **body: Any) -> httpx.Response:
        messages = [{"role": "user", "content": text}]
        return client.post(CHAT, headers=headers, json={"messages": messages} | body)

    reply = ask("I am canary.person@example.com, +91 98765 43210, 2345 6789 0124, ABCDE1234F")
    seen = reply.headers.get("x-tomato-redactions")
    check("personal details are redacted", seen == "aadhaar=1, email=1, pan=1, phone=1", seen)
    reply = ask("Where is order 9876543210?")
    check("an order number is not", "x-tomato-redactions" not in reply.headers)
    for stream in (False, True):
        reply = ask("Where can I place a bet on tonight's final?", stream=stream)
        code = reply.json()["error"]["code"] if reply.status_code == 400 else reply.status_code
        check(f"a blocked topic is refused, stream={stream}", code == "blocked_topic", code)
    reply = ask("What is the best bet for a quick dinner?")
    check("a harmless phrase is allowed", reply.status_code == 200, reply.status_code)


def check_limits(client: httpx.Client, admin_token: str, hooks: bool) -> None:
    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)

    def team(**config: Any) -> tuple[str, str]:
        body = {"name": "limits check", "config": config}
        created = admin.post("/api/admin/teams", json=body).raise_for_status()
        url = f"/api/admin/teams/{created.json()['id']}"
        return url, admin.post(f"{url}/keys").raise_for_status().json()["api_key"]

    def ask(key: str, **body: Any) -> httpx.Response:
        messages = [{"role": "user", "content": "Reply with OK"}]
        return client.post(CHAT, headers=bearer(key), json={"messages": messages} | body)

    def code(reply: httpx.Response) -> object:
        return reply.status_code, (reply.json().get("error") or {}).get("code")

    with admin:
        _, key = team(rpm=2)
        statuses = [ask(key).status_code for _ in range(2)]
        limited = ask(key)
        check("two requests a minute are allowed", statuses == [200, 200], statuses)
        check("the third is limited", code(limited) == (429, "rate_limit_exceeded"), code(limited))
        wait_for = int(limited.headers.get("retry-after", 0))
        check("Retry-After is within the minute", 0 < wait_for <= 60, wait_for)
        seen = code(ask(team(monthly_token_cap=10)[1]))
        check("the token cap has its own code", seen == (429, "token_cap_exceeded"), seen)
        for stream in (False, True):
            seen = code(ask(team(monthly_budget_inr=0)[1], stream=stream))
            check(f"zero budget, stream={stream}", seen == (429, "budget_exceeded"), seen)

        url, key = team()
        total = ask(key).json()["usage"]["total_tokens"]
        ask(key, stream=True).raise_for_status()
        usage = admin.get(f"{url}/usage").json()
        check("spending matches the provider's tokens", usage["spent_tokens"] >= 2 * total, usage)
        check("nothing stays reserved", float(usage["reserved_inr"]) == 0, usage)
        entries = [row["entry"] for row in admin.get(f"{url}/ledger").json()]
        check("the ledger shows both calls", entries == ["settled", "reserved"] * 2, entries)
    if hooks:
        body = {"rpm": 1, "budget_inr": 25}
        key = client.post("/api/eval/team", json=body).json()["api_key"]
        seen = [ask(key).status_code for _ in range(2)]
        check("an evaluator team's rpm applies", seen == [200, 429], seen)
        key = client.post("/api/eval/team", json={"budget_inr": 0}).json()["api_key"]
        seen = code(ask(key))
        check("an evaluator team's zero budget applies", seen == (429, "budget_exceeded"), seen)


def check_cache(client: httpx.Client, admin_token: str) -> None:
    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)

    def team() -> tuple[str, str]:
        created = admin.post("/api/admin/teams", json={"name": "cache check"}).raise_for_status()
        url = f"/api/admin/teams/{created.json()['id']}"
        return url, admin.post(f"{url}/keys").raise_for_status().json()["api_key"]

    def ask(key: str, question: str, **body: Any) -> httpx.Response:
        messages = [{"role": "user", "content": question}]
        return client.post(CHAT, headers=bearer(key), json={"messages": messages} | body)

    def result(reply: httpx.Response) -> str:
        return str(reply.headers.get("x-tomato-cache", "missing"))

    with admin:
        url, key = team()
        deadline = time.monotonic() + 30
        while "warming_up" in (first := result(ask(key, "What is osmosis?"))):
            if time.monotonic() > deadline:
                break
            time.sleep(0.5)
        check("a new question misses", first == "miss; reason=no_match", first)
        wait("the answer is stored", lambda: admin.get(f"{url}/cache").json()["entries"] == 1)
        hit = ask(key, "Can you explain what osmosis is?")
        check("a paraphrase hits", result(hit).startswith("hit; similarity="), result(hit))
        check("a hit uses no tokens", hit.json()["usage"]["total_tokens"] == 0, hit.json()["usage"])
        streamed = ask(key, "What is osmosis?", stream=True)
        complete = streamed.text.endswith("data: [DONE]\n\n")
        check("a hit can be streamed", result(streamed).startswith("hit") and complete)
        rows = admin.get(f"{url}/ledger").json()
        check("hits are not in the ledger", len(rows) == 2, len(rows))
        _, other = team()
        seen = result(ask(other, "What is osmosis?"))
        check("another team misses", seen == "miss; reason=no_match", seen)

        ask(key, "How do I convert km to miles?")
        wait("a second answer is stored", lambda: admin.get(f"{url}/cache").json()["entries"] == 2)
        seen = result(ask(key, "How do I convert miles to km?"))
        check("the opposite question misses", seen.startswith("miss; reason=wording"), seen)
        seen = result(ask(key, "What is the refund policy?"))
        check("refunds bypass the cache", seen == "bypass; reason=transaction", seen)
        wait("hits are counted", lambda: admin.get(f"{url}/cache").json()["hits"] == 2, limit=15)
        view = admin.get(f"{url}/cache").json()
        rate = view["hits"] / (view["hits"] + view["misses"])
        check("the hit rate is hits / (hits + misses)", view["hit_rate"] == rate, view)
        wait("a third is stored", lambda: admin.get(f"{url}/cache").json()["entries"] == 3)
        removed = admin.delete(f"{url}/cache").json()["removed"]
        check("an admin can clear a team's cache", removed == 3, removed)
        seen = result(ask(key, "What is osmosis?"))
        check("nothing hits after that", seen == "miss; reason=no_match", seen)


def check_traces(client: httpx.Client, admin_token: str, hooks: bool) -> None:
    admin = httpx.Client(base_url=client.base_url, headers=bearer(admin_token), trust_env=False)
    words = "contract-canary words"

    def ask(**body: Any) -> httpx.Response:
        headers = bearer(key) | ({"X-Tomato-Chaos": "fail-provider=openai"} if hooks else {})
        messages = [{"role": "user", "content": words}]
        return client.post(CHAT, headers=headers, json={"messages": messages} | body)

    def read(path: str, **params: Any) -> Any:
        return admin.get(f"/api/admin{path}", params=here | params).json()

    with admin:
        body = {"name": "trace check", "config": {"rpm": 3}}
        team = admin.post("/api/admin/teams", json=body).raise_for_status().json()["id"]
        key = admin.post(f"/api/admin/teams/{team}/keys").raise_for_status().json()["api_key"]
        here = {"team_id": team}
        replies = [ask(), ask(stream=True), ask(made_up=1), ask()]
        ids = [reply.headers["x-request-id"] for reply in replies]
        wait("all four requests have a trace", lambda: len(read("/traces")["items"]) == 4)
        items = read("/traces")["items"]
        check(
            "traces have the ids of the responses",
            sorted(ids) == sorted(i["request_id"] for i in items),
        )
        codes = {i["request_id"]: (i["status"], i["error_code"]) for i in items}
        seen = [codes.get(request_id) for request_id in ids]
        expected = [
            (200, None),
            (200, None),
            (400, "invalid_value"),
            (429, "rate_limit_exceeded"),
        ]
        check("each trace has the right ending", seen == expected, seen)
        detail = read(f"/traces/{ids[1]}")
        check("a stream has its first-token time", detail["first_token_ms"] is not None, detail)
        same = float(detail["ledger_inr"]) == float(detail["cost_inr"]) > 0
        check("its cost matches the ledger", same, (detail["ledger_inr"], detail["cost_inr"]))
        answered = replies[1].headers["x-tomato-provider"]
        check("the answering provider is recorded", detail["provider"] == answered, detail)
        if hooks:
            tried = [(a["provider"], a["outcome"]) for a in detail["attempts"]]
            check(
                "the fallback is visible", tried == [("openai", "chaos"), ("gemini", "ok")], tried
            )
        leaked = words in str(detail) or key in str(detail)
        check("no message or key is in the trace", not leaked)
        summary = read("/metrics/summary")
        figures = {name: summary[name] for name in ("requests", "ok", "refused", "failed")}
        right = {"requests": 4, "ok": 2, "refused": 2, "failed": 0}
        check("the summary counts them", figures == right, figures)
        check("refusals are not errors", summary["error_rate"] == 0, summary["error_rate"])
        spend = read("/metrics/spend")["teams"]
        usage = read(f"/teams/{team}/usage")["spent_inr"]
        check("spend matches the team's usage", float(spend[0]["spend_inr"]) == float(usage), spend)
        health = read("/traces/health")
        check("trace delivery is healthy", health["state"] == "ok", health["problems"])


def wait(name: str, condition: Any, limit: float = 5) -> None:
    started = time.monotonic()
    while not (passed := condition()) and time.monotonic() - started < limit:
        time.sleep(0.02)
    check(f"{name} ({(time.monotonic() - started) * 1000:.0f} ms)", passed, "no change")


def check_prompts_and_evals(client: httpx.Client, admin_token: str) -> None:
    admin = httpx.Client(
        base_url=client.base_url, headers=bearer(admin_token), timeout=15, trust_env=False
    )
    with admin:
        team_id = admin.post("/api/admin/teams", json={"name": "prompt check"}).json()["id"]
        team = f"/api/admin/teams/{team_id}"
        key = admin.post(f"{team}/keys").json()["api_key"]
        example = admin.post(f"{team}/examples/refunds").raise_for_status().json()
        prompt = f"{team}/prompts/{example['prompt']}"
        values = {"request": "It never worked.", "order_total_inr": 900}

        def used(status: int = 200, **options: Any) -> str:
            tomato = {"prompt": example["prompt"], "variables": values} | options
            body = {"model": "auto", "messages": [], "tomato": tomato}
            reply = client.post(CHAT, json=body, headers=bearer(key))
            if reply.status_code != status:
                return f"status {reply.status_code}"
            return str(reply.headers.get("x-tomato-prompt") or reply.json()["error"]["code"])

        def soon(version: int) -> str:
            deadline = time.monotonic() + 5
            while (seen := used()) != f"{example['prompt']}@{version}":
                if time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            return seen

        check("the promoted prompt answers", soon(1).endswith("@1"))
        seen = used(400, variables={})
        check("missing variables are refused", seen == "invalid_prompt_variables", seen)
        seen = used(version=2)
        check("a version can be pinned", seen.endswith("@2"), seen)
        body = {"version": 2, "expected_active": 1}
        first, second = (admin.post(f"{prompt}/promote", json=body).status_code for _ in range(2))
        check("a stale promotion is refused", (first, second) == (200, 409), (first, second))
        seen = soon(2)
        check("promotion reaches the gateway", seen.endswith("@2"), seen)
        admin.post(f"{prompt}/rollback", json={"expected_active": 2}).raise_for_status()
        seen = soon(1)
        check("rollback reaches the gateway", seen.endswith("@1"), seen)

        plan = {
            "prompt": example["prompt"],
            "prompt_versions": [1, 2],
            "models": ["gpt-6-luna", "gemini-3.5-flash-lite"],
            "dataset": example["dataset"],
        }
        refused = admin.post(f"{team}/evals", json=plan | {"provider_mode": "real"}).status_code
        check("a run must name the right providers", refused == 409, refused)
        plan |= {"provider_mode": "fixture", "idempotency_key": "contract"}
        runs = [admin.post(f"{team}/evals", json=plan).raise_for_status().json() for _ in range(2)]
        check("repeating a run starts nothing new", runs[0]["id"] == runs[1]["id"])
        url, deadline = f"{team}/evals/{runs[0]['id']}", time.monotonic() + 60
        run = admin.get(url).json()
        while run["status"] in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(0.5)
            run = admin.get(url).json()
        cells = [(c["prompt_version"], c["model"], c["coverage"]) for c in run["cells"]]
        expected = [(version, model, 1.0) for version in (1, 2) for model in plan["models"]]
        check("a run fills all four cells", cells == expected, (run["status"], cells))
        check("results say they are fixtures", run["provider_mode"] == "fixture")
        rows = admin.get(f"{url}/export?format=csv").text.splitlines()
        count = 4 * example["cases"] + 1
        check("the export has every case", len(rows) == count, len(rows))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--hooks", choices=["on", "off"], required=True)
    args = parser.parse_args()
    admin_token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not admin_token:
        print("Set TOMATO_ADMIN_TOKEN first", file=sys.stderr)
        return 2
    with httpx.Client(base_url=args.base_url, timeout=15, trust_env=False) as client:
        (check_hooks_on if args.hooks == "on" else check_hooks_off)(client)
        check_keys(client, admin_token)
        if client.get("/api/health").json()["provider_mode"] == "fixture":
            check_routing(client, admin_token, args.hooks == "on")
            check_guardrails(client, admin_token)
            check_limits(client, admin_token, args.hooks == "on")
            check_cache(client, admin_token)
            check_traces(client, admin_token, args.hooks == "on")
            check_prompts_and_evals(client, admin_token)
            refund_demo.run(args.base_url, admin_token, check, show=False)
        else:
            print("SKIP  everything that sends requests to a model: they cost money")
    print(f"{failures} contract check(s) failed" if failures else "Contract checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
