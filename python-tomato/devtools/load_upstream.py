"""A SYNTHETIC model provider for load tests: a separate process with a fixed, scripted timing.

It speaks the providers' streaming format and records, on this computer's monotonic clock, when
each request arrived and every interval it spent waiting on purpose. Never evidence about a real
provider.
"""

import argparse
import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

MARK = "load-"  # the message's last word is this and the request's name


def word(position: int) -> str:
    return f"word{position} "


def create_app() -> FastAPI:
    app = FastAPI()
    script: dict[str, Any] = {"first_ms": 300, "gap_ms": 25, "events": 40, "models": {}}
    records: list[dict[str, Any]] = []

    @app.post("/script")
    async def change(request: Request) -> dict[str, Any]:
        """`models` gives a model its own behaviour, such as {"status": 429} or {"first_ms": 9}."""
        script.update(await request.json())
        return script

    @app.get("/records")
    async def read(clear: bool = False) -> Response:
        seen = list(records)
        if clear:
            records.clear()
        return JSONResponse(seen)

    @app.post("/v1/chat/completions", response_model=None)
    async def completions(request: Request) -> Response:
        received = time.perf_counter()
        raw = await request.body()
        body = json.loads(raw)
        plan = script | script["models"].get(body["model"], {})
        name = str(body["messages"][-1]["content"]).rsplit(MARK, 1)[-1]
        waits: list[tuple[float, float]] = []
        record = {
            "name": name,
            "model": body["model"],
            "received": received,
            "first": None,
            "waits": waits,
            "leaked": b"@example.com" in raw,
        }
        records.append(record)
        if status := plan.get("status"):
            error = {"error": {"code": "scripted", "message": "scripted failure"}}
            headers = {"retry-after": str(plan["retry_after"])} if "retry_after" in plan else None
            return JSONResponse(error, status, headers=headers)

        async def events() -> AsyncIterator[bytes]:
            for position in range(plan["events"]):
                began = time.perf_counter()
                await asyncio.sleep(plan["gap_ms" if position else "first_ms"] / 1000)
                ended = time.perf_counter()
                waits.append((began, ended))
                record["first"] = record["first"] or ended
                yield _event([{"index": 0, "delta": {"content": word(position)}}])
            yield _event([{"index": 0, "delta": {}, "finish_reason": "stop"}])
            count = plan["events"]
            usage = {
                "prompt_tokens": 60,
                "completion_tokens": count,
                "total_tokens": 60 + count,
            }
            yield _event([], usage=usage)
            yield b"data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    return app


def _event(choices: list[dict[str, Any]], **extra: Any) -> bytes:
    return f"data: {json.dumps({'choices': choices, **extra})}\n\n".encode()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    arguments = parser.parse_args()
    uvicorn.run(create_app(), host="127.0.0.1", port=arguments.port, log_level="warning")
