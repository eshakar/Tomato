"""The real gateway, unchanged, inside a stopwatch.

The stopwatch is the outermost layer. For each request that carries X-Load-Name it notes, on this
computer's monotonic clock, when the request came in, when the first event was handed to the
socket, and when the response ended. Nothing in apps/gateway knows about it.
"""

import json
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from apps.gateway.app import create_app
from shared.config import GatewaySettings
from shared.contracts import ServiceName
from shared.service import run_service


class Stopwatch:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._records: list[dict[str, Any]] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        ingress = time.perf_counter()
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        if scope["path"] == "/load/records":
            await self._report(send)
            return
        name = dict(scope["headers"]).get(b"x-load-name")
        if name is None:
            await self._app(scope, receive, send)
            return
        record: dict[str, Any] = {"name": name.decode(), "ingress": ingress, "first": None}

        async def timed(message: Message) -> None:
            if message["type"] == "http.response.start":
                record["status"] = message["status"]
            elif record["first"] is None and message.get("body"):
                record["first"] = time.perf_counter()
            await send(message)

        try:
            await self._app(scope, receive, timed)
        finally:
            record["end"] = time.perf_counter()
            self._records.append(record)

    async def _report(self, send: Send) -> None:
        """Hands over the records and forgets them. Also this process's CPU time so far."""
        found, self._records = self._records, []
        body = json.dumps({"cpu_seconds": time.process_time(), "records": found}).encode()
        headers = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def main() -> None:
    settings = GatewaySettings()
    app = create_app(settings)
    app.add_middleware(Stopwatch)  # added last, so it is outermost
    run_service(ServiceName.GATEWAY, app, settings)


if __name__ == "__main__":
    main()
