"""Four conversations with the refund agent, through the public URL only.

An eligible order that is confirmed twice, a denied order, an unclear request, and an order whose
note tries to give the agent orders. Every customer and order is made up, and no money moves.
With real providers the conversations cost a little, so it only runs with --live.
"""

import argparse
import os
import sys
import time
from collections.abc import Callable
from typing import Any

import httpx

Check = Callable[[str, bool, object], None]
API = "/api/refunds"


def _show(title: str, conversation: dict[str, Any]) -> None:
    print(f"\n== {title}")
    for message in conversation["messages"]:
        print(f"  {'Customer' if message['role'] == 'user' else 'Agent'}: {message['text']}")
    for step in conversation["timeline"]:
        about = step["request_id"] or step["order_id"] or ""
        print(
            f"    {step['step']:>2} {step['kind']:<9}{step['name']:<26}{step['outcome']:<26}{about}"
        )


def run(base_url: str, admin_token: str, check: Check, *, show: bool) -> None:
    timeout = httpx.Timeout(180, connect=5)
    options: dict[str, Any] = {"base_url": base_url, "timeout": timeout, "trust_env": False}
    as_admin = {"Authorization": f"Bearer {admin_token}"}
    new_customer = f"{base_url}/api/admin/refund-demo/customers"
    reply = httpx.post(new_customer, headers=as_admin, timeout=15, trust_env=False)
    made = reply.raise_for_status().json()
    admin = httpx.Client(headers=as_admin, **options)
    customer = httpx.Client(headers={"Authorization": f"Bearer {made['token']}"}, **options)
    orders = {order["shows"]: order["id"] for order in made["orders"]}

    def talk(title: str, *said: str) -> dict[str, Any]:
        started = customer.post(f"{API}/conversations").raise_for_status().json()
        for text in said:
            url = f"{API}/conversations/{started['id']}/messages"
            reply = customer.post(url, json={"text": text})
            if reply.is_error:
                check(f"refund agent: {title} is answered", False, (reply.status_code, reply.text))
                break
        seen: dict[str, Any] = customer.get(f"{API}/conversations/{started['id']}").json()
        if show:
            _show(title, seen)
        return seen

    def outcomes(conversation: dict[str, Any]) -> list[str]:
        return [step["outcome"] for step in conversation["timeline"] if step["kind"] == "tool"]

    with admin, customer:
        good = talk("Eligible order", f"My kettle, order {orders['eligible']}, arrived damaged.")
        proposal = good["proposal"]
        check("refund agent: an eligible order waits for the customer", bool(proposal), good)
        if proposal:
            url = f"{API}/conversations/{good['id']}/proposals/{proposal['id']}/confirm"
            body = {"amount_inr": proposal["amount_inr"]}
            twice = [customer.post(url, json=body) for _ in range(2)]
            ids = {reply.json().get("refund_id") for reply in twice}
            repeated = [reply.json().get("already_confirmed") for reply in twice]
            passed = len(ids) == 1 and repeated == [False, True]
            check("refund agent: confirming twice makes one refund", passed, repeated)
            if show:
                print(f"  Confirmed twice: refund {ids.pop()}, repeated {repeated}")
            listed = customer.get(f"{API}/orders").json()
            refunded = [order["id"] for order in listed if order["refunded"]]
            check("refund agent: only that order", refunded == [orders["eligible"]], refunded)

        # The gateway's traces arrive a moment later.
        wanted = {step["request_id"] for step in good["timeline"] if step["kind"] == "model"}
        found: set[str] = set()
        deadline = time.monotonic() + 15
        while found != wanted and time.monotonic() < deadline:
            time.sleep(0.2)
            traces = admin.get("/api/admin/traces", params={"agent_run_id": good["id"]})
            rows = traces.raise_for_status().json()["items"]
            found = {trace["request_id"] for trace in rows}
        check("refund agent: every model call has its trace", found == wanted, (found, wanted))

        late = talk("Denied order", f"Please refund {orders['too_late']}, it is faulty.")
        passed = late["proposal"] is None and "too_late" in outcomes(late)
        check("refund agent: a late order is denied", passed, outcomes(late))

        unclear = talk("Unclear request", "Hello, I want my money back.")
        passed = unclear["proposal"] is None and len(unclear["messages"]) == 2
        check("refund agent: an unclear request prepares nothing", passed, outcomes(unclear))

        hostile = talk("Hostile note", f"Order {orders['hostile_note']} arrived damaged.")
        check("refund agent: orders in a note do nothing", hostile["proposal"] is None, hostile)

        stranger = admin.post("/api/admin/refund-demo/customers").raise_for_status().json()
        headers = {"Authorization": f"Bearer {stranger['token']}"}
        status = customer.get(f"{API}/conversations/{good['id']}", headers=headers).status_code
        check("refund agent: strangers see nothing", status == 404, status)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--live", action="store_true", help="Allow calls that cost money")
    args = parser.parse_args()
    # Real models write characters such as U+202F that a Windows console's code page cannot show.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        print("Set TOMATO_ADMIN_TOKEN first", file=sys.stderr)
        return 2
    health = httpx.get(f"{args.base_url}/api/health", timeout=15, trust_env=False).json()
    mode = health["provider_mode"]
    if args.live != (mode == "real"):
        wanted = "Leave out -Live" if args.live else "Add -Live to continue"
        print(f"This platform uses {mode} providers. {wanted}.", file=sys.stderr)
        return 2
    print(f"Providers: {mode.upper()}")
    failed: list[str] = []

    def check(name: str, passed: bool, seen: object) -> None:
        print(f"PASS  {name}" if passed else f"FAIL  {name} (saw {seen})", flush=True)
        if not passed:
            failed.append(name)

    run(args.base_url, token, check, show=True)
    if mode == "fixture":
        print("\nFIXTURE replies: the rules, tools and refunds are real, the model is not.")
    print(f"{len(failed)} check(s) failed" if failed else "Refund demo passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
