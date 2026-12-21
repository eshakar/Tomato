"""Black-box checks of the Phase 01 contract. Uses only the public base URL."""

import argparse
import os
import sys
import time
from typing import Any

import httpx

PROBE = "/v1/tomato/probe"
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


def wait(name: str, condition: Any, limit: float = 5) -> None:
    started = time.monotonic()
    while not (passed := condition()) and time.monotonic() - started < limit:
        time.sleep(0.02)
    check(f"{name} ({(time.monotonic() - started) * 1000:.0f} ms)", passed, "no change")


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
    print(f"{failures} contract check(s) failed" if failures else "Contract checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
