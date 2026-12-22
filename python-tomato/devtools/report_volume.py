"""How long the report endpoints take when the day holds many traces.

Real requests through the gateway (SYNTHETIC provider) give real trace rows. Copies of them, spread
over the last 24 hours, then fill the table to each size, and every report is timed against it.
"""

import argparse
import asyncio
import secrets
import statistics
import sys
import time

import httpx

from devtools.load_lab import Lab, callers, computer, open_lab, settle
from devtools.native_stack import wait_for

CONTROL_PORT = 8128
REPORTS = [
    "/traces?limit=50",
    "/metrics/summary",
    "/metrics/series",
    "/metrics/providers",
    "/metrics/spend",
]

# Copies of the real rows: new ids, spread evenly over the last day.
FILL = """
INSERT INTO request_traces (
    request_id, started_at, provider_mode, team_id, key_id, key_prefix, status, outcome,
    error_code, streamed, first_token_ms, total_ms, requested_model, strategy, chaos, provider,
    model, prompt_version, fallback, repair, input_tokens, output_tokens, cost_inr, billing,
    cache_result, cache_reason, cache_similarity, shared_rate_limit, redactions, agent_run_id,
    agent_step, decision, attempts
)
SELECT
    'req_fill_' || md5(random()::text), now() - random() * interval '24 hours', provider_mode,
    team_id, key_id, key_prefix, status, outcome, error_code, streamed, first_token_ms,
    total_ms + (random() * 400)::int, requested_model, strategy, chaos, provider, model,
    prompt_version, fallback, repair, input_tokens, output_tokens, cost_inr, billing,
    cache_result, cache_reason, cache_similarity, shared_rate_limit, redactions, agent_run_id,
    agent_step, decision, attempts
FROM (SELECT * FROM request_traces WHERE request_id NOT LIKE 'req_fill_%') real,
     generate_series(1, $1)
"""


async def measure(lab: Lab, sizes: list[int], repeats: int, token: str) -> None:
    await lab.script(first_ms=5, gap_ms=1, events=5)
    keys = await lab.teams(10)
    async with callers(lab, keys, 20) as people:
        for _ in range(5):
            await asyncio.gather(*(person.ask() for person in people))
    real, _ = await settle(lab, 100)
    team = await lab.sql("SELECT team_id FROM request_traces LIMIT 1")
    admin = {"Authorization": f"Bearer {token}"}
    url = f"http://127.0.0.1:{CONTROL_PORT}/api/admin"
    print(f"{real} real traces, copied to each size. Milliseconds are the median of {repeats}.\n")
    print(
        "| Traces in the last day | " + " | ".join(f"`{r.split('?')[0]}`" for r in REPORTS) + " |"
    )
    print("|---" * (len(REPORTS) + 1) + "|")
    async with httpx.AsyncClient(base_url=url, headers=admin, timeout=120) as client:
        for size in sizes:
            have = await lab.sql("SELECT count(*) FROM request_traces")
            if size > have:
                await lab.sql(FILL, -(-(size - have) // real))
                await lab.sql("ANALYZE request_traces")
            have = await lab.sql("SELECT count(*) FROM request_traces")
            cells = []
            for report in REPORTS:
                for scope in ({}, {"team_id": str(team)}):
                    times = []
                    for _ in range(repeats):
                        began = time.perf_counter()
                        (await client.get(report, params=scope)).raise_for_status()
                        times.append((time.perf_counter() - began) * 1000)
                    cells.append(f"{statistics.median(times):,.0f}")
            pairs = [f"{cells[i]} / {cells[i + 1]}" for i in range(0, len(cells), 2)]
            print(f"| {have:,} | " + " | ".join(pairs) + " |", flush=True)
    print("\nEach cell: all teams / one of the ten teams.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000, 1_000_000])
    parser.add_argument("--repeats", type=int, default=5)
    options = parser.parse_args()
    token = secrets.token_urlsafe(32)  # for this lab only, never shown
    with open_lab() as lab:
        lab.launch("control", "apps.control", port=CONTROL_PORT, TOMATO_ADMIN_TOKEN=token)
        wait_for(f"http://127.0.0.1:{CONTROL_PORT}/readyz", lab.processes["control"])
        about = computer() | {"postgres": asyncio.run(lab.sql("SHOW server_version"))}
        print(", ".join(f"{name}: {value}" for name, value in about.items()) + "\n")
        asyncio.run(measure(lab, options.sizes, options.repeats, token))
    return 0


if __name__ == "__main__":
    sys.exit(main())
