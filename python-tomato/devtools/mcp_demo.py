"""Asks the MCP server "Which team spent the most yesterday?" the way an MCP client does: it starts
`python -m apps.metrics_mcp` over stdio, lists the tools and calls one. Then it shows that the
server refuses to start with the admin token.

    python -m devtools.mcp_demo [--control-url http://127.0.0.1:8080] [--period yesterday]

The reader token comes from TOMATO_METRICS_READER_TOKEN or .local/metrics-reader-token, which
scripts\\dev.ps1 makes. Neither token is printed.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

BACKEND = Path(__file__).resolve().parent.parent
LOCAL = BACKEND.parent / ".local"


def token(variable: str, file: str) -> str:
    value = os.environ.get(variable) or ""
    if not value and (LOCAL / file).exists():
        value = (LOCAL / file).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"Set {variable}, or start the platform once with scripts\\dev.ps1")
    return value


def server(control_url: str, secret: str) -> StdioServerParameters:
    # Only what the server needs: no other secret reaches it.
    keep = ("SYSTEMROOT", "PATH", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env |= {"TOMATO_CONTROL_URL": control_url, "TOMATO_METRICS_READER_TOKEN": secret}
    return StdioServerParameters(
        command=sys.executable, args=["-m", "apps.metrics_mcp"], env=env, cwd=str(BACKEND)
    )


async def ask(control_url: str, period: str) -> None:
    reader = token("TOMATO_METRICS_READER_TOKEN", "metrics-reader-token")
    async with Client(server(control_url, reader)) as client:
        tools = (await client.list_tools()).tools
        for tool in tools:
            read_only = tool.annotations.read_only_hint if tool.annotations else None
            print(f"  tool {tool.name}: read-only {read_only}")
        print(f'\nQ: Which team spent the most {period}?  -> spend_by_team(period="{period}")')
        result = await client.call_tool("spend_by_team", {"period": period, "limit": 5})
        answer: dict[str, Any] = result.structured_content or {}
        if result.is_error:
            raise SystemExit(f"  error: {result.content}")
        window = answer["window"]
        print(f"A: {answer['answer']}")
        print(f"   window {window['from_utc']} to {window['to_utc']} (UTC), {window['timezone']}")
        print(f"   providers: {window['provider_mode']}; total INR {answer['total_inr']}")
        for team in answer["teams"]:
            print(
                f"   {team['rank']}. {team['team_name']}: INR {team['spend_inr']}, "
                f"{team['calls']} calls"
            )
        latency = await client.call_tool("latency_summary", {"period": period})
        print(f"\nlatency_summary: {(latency.structured_content or {}).get('answer')}")
        print("\nWhat the client received, as text:")
        print("  " + json.dumps(answer)[:400] + " ...")


async def refuse(control_url: str) -> None:
    admin = token("TOMATO_ADMIN_TOKEN", "admin-token")
    print("\nWith the admin token instead:")
    try:
        async with Client(server(control_url, admin), read_timeout_seconds=20) as client:
            await client.list_tools()
        print("  FAIL: the server started")
    except Exception as error:  # any refusal will do; show what kind it was
        print(f"  refused to start ({type(error).__name__})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--control-url", default="http://127.0.0.1:8080")
    parser.add_argument("--period", default="yesterday")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    asyncio.run(ask(args.control_url, args.period))
    asyncio.run(refuse(args.control_url))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
