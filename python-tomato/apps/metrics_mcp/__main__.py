"""Started by an MCP client over stdio: `python -m apps.metrics_mcp`. Stdout carries the
protocol, so everything else goes to stderr."""

import asyncio
import sys
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

from apps.metrics_mcp.server import Control, RoleError, check_role, create_server
from shared.config import MetricsMcpSettings


async def serve(settings: MetricsMcpSettings) -> None:
    token = settings.metrics_reader_token.get_secret_value()
    async with httpx.AsyncClient(
        base_url=settings.control_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=settings.mcp_timeout_seconds,
        follow_redirects=False,
    ) as http:
        control = Control(http)
        await check_role(control)
        await create_server(control, ZoneInfo(settings.billing_timezone)).run_stdio_async()


def main() -> int:
    try:
        settings = MetricsMcpSettings()
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        print(f"tomato-metrics: {problems}", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(settings))
    except RoleError as error:
        print(f"tomato-metrics: {error}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
