"""Compares both example refund prompts on two models, and prints the four results.

It always prints the highest possible cost first. With real providers it stops there, unless --live
and --budget-inr say to go on. Fixture results come from made-up answers and measure nothing.
"""

import argparse
import os
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

DEFAULT_MODELS = ["openai/gpt-oss-20b", "gemini-3.5-flash-lite"]
OPEN = ("queued", "running")


def show(run: dict[str, Any]) -> None:
    print(f"\n{'prompt':<8}{'model':<24}{'accuracy':>9}{'coverage':>10}", end="")
    print(f"{'p50 ms':>9}{'p95 ms':>9}{'tokens':>9}{'INR':>12}")
    for cell in run["cells"]:
        accuracy = "-" if cell["accuracy"] is None else f"{cell['accuracy']:.1%}"
        p50, p95 = (
            "-" if cell[name] is None else f"{cell[name]:.0f}"
            for name in ("latency_ms_p50", "latency_ms_p95")
        )
        tokens = cell["input_tokens"] + cell["output_tokens"]
        print(
            f"v{cell['prompt_version']:<7}{cell['model']:<24}{accuracy:>9}{cell['coverage']:>10.1%}"
            f"{p50:>9}{p95:>9}{tokens:>9}{Decimal(cell['cost_inr']):>12.6f}"
        )
    print(f"Total: INR {Decimal(run['cost_inr']):.6f}. Failed cases count as wrong.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    parser.add_argument("--team-id", help="Default: a new team")
    parser.add_argument("--live", action="store_true", help="Allow calls that cost money")
    parser.add_argument("--budget-inr", type=Decimal, help="The most a live run may spend")
    parser.add_argument("--out", type=Path, required=True, help="Folder for the exported results")
    args = parser.parse_args()
    token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not token:
        print("Set TOMATO_ADMIN_TOKEN first", file=sys.stderr)
        return 2

    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(
        base_url=args.base_url, headers=headers, timeout=30, trust_env=False
    ) as admin:

        def call(method: str, path: str, **request: Any) -> Any:
            reply = admin.request(method, path, **request)
            if reply.is_error:
                raise SystemExit(f"{method} {path}: {reply.status_code} {reply.text[:500]}")
            return reply.json()

        mode = admin.get("/api/health").json()["provider_mode"]
        if args.live != (mode == "real"):
            wanted = "Leave out -Live" if args.live else "Add -Live to continue"
            print(f"This platform uses {mode} providers. {wanted}.", file=sys.stderr)
            return 2
        team = args.team_id
        if team is None:
            team = call("POST", "/api/admin/teams", json={"name": "refund comparison"})["id"]
        base = f"/api/admin/teams/{team}"
        example = call("POST", f"{base}/examples/refunds")
        plan = {
            "prompt": example["prompt"],
            "prompt_versions": [1, 2],
            "models": args.models,
            "dataset": example["dataset"],
            "dataset_version": example["dataset_version"],
        }
        estimate = call("POST", f"{base}/evals/estimate", json=plan)
        print(f"Providers: {mode.upper()}")
        print(
            f"{estimate['calls']} calls, at most INR {Decimal(estimate['maximum_inr']):.4f} "
            f"if none is retried (prices of {estimate['pricing_version']})"
        )
        if mode == "real" and args.budget_inr is None:
            print("Nothing was sent. To run it, choose a limit with -BudgetInr.")
            return 0
        budget = {} if args.budget_inr is None else {"budget_inr": str(args.budget_inr)}
        run = call("POST", f"{base}/evals", json=plan | {"provider_mode": mode} | budget)
        print(f"Run {run['id']}, for team {team}")
        deadline = time.monotonic() + 3600
        while run["status"] in OPEN and time.monotonic() < deadline:
            time.sleep(1)
            run = call("GET", f"{base}/evals/{run['id']}")
        if run["status"] != "finished":
            print(f"The run is {run['status']} ({run['problem']})", file=sys.stderr)
            return 1
        show(run)
        if mode == "fixture":
            print("FIXTURE results: the answers are made up, so these scores mean nothing.")
        args.out.mkdir(parents=True, exist_ok=True)
        for kind in ("json", "csv"):
            reply = admin.get(f"{base}/evals/{run['id']}/export", params={"format": kind})
            target = args.out / f"eval-{mode}-{run['id']}.{kind}"
            target.write_bytes(reply.raise_for_status().content)
            print(f"Saved {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
