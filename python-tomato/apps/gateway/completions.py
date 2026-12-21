"""POST /v1/chat/completions: choose a model, call its provider, answer in OpenAI's format."""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from apps.gateway.chat_request import read_chat_request
from apps.gateway.directory import TeamContext
from apps.gateway.errors import GatewayError
from apps.gateway.providers.types import (
    Completion,
    Delta,
    FailureKind,
    Provider,
    ProviderCall,
    ProviderError,
    ToolCallDelta,
    Usage,
)
from shared.catalog import Catalog
from shared.config import GatewaySettings
from shared.providers import ProviderName

log = logging.getLogger(__name__)
CLIENT_CLOSED_REQUEST = 499


class ClientDisconnectedError(Exception):
    pass


@dataclass(frozen=True)
class Reply:
    """Fields every response and chunk repeats. The model is the one that really answered."""

    model: str
    id: str = field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex}")
    created: int = field(default_factory=lambda: int(time.time()))

    def chunk(self, choices: list[dict[str, Any]], **extra: Any) -> str:
        body = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": choices,
            **extra,
        }
        return _event(body)


def _event(body: dict[str, Any]) -> str:
    return f"data: {json.dumps(body, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _usage(usage: Usage) -> dict[str, Any]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.prompt_tokens + usage.completion_tokens,
        "prompt_tokens_details": {"cached_tokens": usage.cached_tokens},
        "completion_tokens_details": {"reasoning_tokens": usage.reasoning_tokens},
    }


def _signature(call: ToolCallDelta) -> dict[str, Any]:
    # Where Gemini itself puts it, so the OpenAI SDK returns it with the message next turn.
    if call.signature is None:
        return {}
    return {"extra_content": {"google": {"thought_signature": call.signature}}}


def _tool_call(call: ToolCallDelta) -> dict[str, Any]:
    function = {"name": call.name, "arguments": call.arguments}
    return {"id": call.id, "type": "function", "function": function, **_signature(call)}


def _tool_call_chunk(call: ToolCallDelta) -> dict[str, Any]:
    if call.id is not None:
        return {"index": call.index, **_tool_call(call)}
    return {"index": call.index, "function": {"arguments": call.arguments}, **_signature(call)}


def _completion_body(reply: Reply, completion: Completion) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": completion.content,
        "refusal": completion.refusal,
    }
    if completion.tool_calls:
        message["tool_calls"] = [_tool_call(call) for call in completion.tool_calls]
    choice = {
        "index": 0,
        "message": message,
        "logprobs": None,
        "finish_reason": completion.finish_reason,
    }
    return {
        "id": reply.id,
        "object": "chat.completion",
        "created": reply.created,
        "model": reply.model,
        "choices": [choice],
        # null when the provider did not report it. Never an estimate.
        "usage": _usage(completion.usage) if completion.usage else None,
    }


def to_gateway_error(error: ProviderError) -> GatewayError:
    if error.kind is FailureKind.REJECTED:
        return GatewayError(
            400,
            "provider_rejected_request",
            "The model provider refused this request as invalid.",
        )
    status, code, message = {
        FailureKind.RATE_LIMITED: (
            503,
            "provider_rate_limited",
            "The model provider is over its own rate limit. This is not your team's limit.",
        ),
        FailureKind.TIMEOUT: (504, "provider_timeout", "The model provider took too long."),
        FailureKind.CREDENTIALS: (
            502,
            "provider_misconfigured",
            "The gateway's access to the model provider is not set up correctly.",
        ),
        FailureKind.MODEL_NOT_FOUND: (
            502,
            "provider_misconfigured",
            "The model provider does not offer the selected model.",
        ),
    }.get(error.kind, (502, "provider_unavailable", "The model provider could not be reached."))
    retry = {"Retry-After": str(max(1, round(error.retry_after)))} if error.retry_after else None
    return GatewayError(status, code, message, type_="server_error", headers=retry)


async def _disconnected(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def until_disconnect[T](receive: Receive, work: Awaitable[T], deadline: float) -> T:
    """Awaits `work`, cancelling it, and so its upstream call, if the client leaves."""
    task = asyncio.ensure_future(work)
    gone = asyncio.create_task(_disconnected(receive))
    try:
        async with asyncio.timeout_at(deadline):
            await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise ClientDisconnectedError
        return task.result()
    finally:
        task.cancel()
        gone.cancel()
        await asyncio.gather(task, gone, return_exceptions=True)


class EventStream(Response):
    """Streams events, and stops the generator as soon as the client disconnects."""

    media_type = "text/event-stream"

    def __init__(self, events: AsyncGenerator[str], headers: dict[str, str]) -> None:
        self.status_code = 200
        self.background = None
        self.body = b""
        self._events = events
        self.init_headers(headers | {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        del self.headers["content-length"]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def pump() -> None:
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            async for event in self._events:
                body = event.encode()
                await send({"type": "http.response.body", "body": body, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        sending = asyncio.create_task(pump())
        gone = asyncio.create_task(_disconnected(receive))
        try:
            await asyncio.wait({sending, gone}, return_when=asyncio.FIRST_COMPLETED)
            if sending.done():
                sending.result()
            else:
                log.info("client_disconnected streaming=true")
        finally:
            sending.cancel()
            gone.cancel()
            await asyncio.gather(sending, gone, return_exceptions=True)
            await self._events.aclose()  # closes the upstream connection too


async def _next(deltas: AsyncGenerator[Delta]) -> Delta | None:
    return await anext(deltas, None)


async def _events(
    reply: Reply,
    first: Delta,
    deltas: AsyncGenerator[Delta],
    *,
    provider: ProviderName,
    include_usage: bool,
    deadline: float,
) -> AsyncGenerator[str]:
    # With include_usage, OpenAI puts "usage": null on every chunk except the last.
    extra = {"usage": None} if include_usage else {}

    def choice(delta: dict[str, Any], finish: str | None = None) -> str:
        item = {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
        return reply.chunk([item], **extra)

    async with aclosing(deltas):
        try:
            yield choice({"role": "assistant", "content": None if first.tool_calls else ""})
            delta: Delta | None = first
            while delta is not None:
                body: dict[str, Any] = {}
                if delta.content is not None:
                    body["content"] = delta.content
                if delta.refusal is not None:
                    body["refusal"] = delta.refusal
                if delta.tool_calls:
                    body["tool_calls"] = [_tool_call_chunk(call) for call in delta.tool_calls]
                if body:
                    yield choice(body)
                if delta.finish_reason:
                    yield choice({}, delta.finish_reason)
                if delta.usage and include_usage:
                    yield reply.chunk([], usage=_usage(delta.usage))
                async with asyncio.timeout_at(deadline):
                    delta = await _next(deltas)
        except (ProviderError, TimeoutError) as error:
            failure = (
                error
                if isinstance(error, ProviderError)
                else ProviderError(provider, FailureKind.TIMEOUT)
            )
            _log_failure(failure, streaming=True)
            # The 200 is already sent, so the stream itself reports the failure. There is no
            # finish_reason and no [DONE]: the answer must not look complete.
            yield _event({"error": to_gateway_error(failure).body()})
            return
    yield "data: [DONE]\n\n"


def _log_failure(error: ProviderError, *, streaming: bool) -> None:
    log.warning(
        "provider_failed provider=%s kind=%s status=%s code=%s streaming=%s",
        error.provider.value,
        error.kind.value,
        error.status,
        error.upstream_code,
        streaming,
    )


async def create_chat_completion(
    request: Request,
    team: TeamContext,
    *,
    settings: GatewaySettings,
    catalog: Catalog,
    providers: dict[ProviderName, Provider],
) -> Response:
    chat = await read_chat_request(request, settings.max_request_bytes)
    candidates = catalog.candidates(
        chat.model,
        allowed=team.config.allowed_models,
        tools=chat.uses_tools,
        reasoning_effort=chat.reasoning_effort,
    )
    if not candidates:
        raise GatewayError(
            400,
            "no_compatible_model",
            "None of the models this team may use supports this combination of tools and "
            "reasoning_effort.",
        )
    model = candidates[0]  # Phase 03 ranks and retries the rest
    provider = providers[model.provider]
    payload, dropped = chat.payload_for(model)
    call = ProviderCall(model, payload)
    reply = Reply(model.id)
    headers = {
        "X-Tomato-Provider": model.provider.value,
        "X-Tomato-Provider-Mode": settings.provider_mode.value,
    }
    if dropped:
        headers["X-Tomato-Dropped-Params"] = ",".join(dropped)
    deadline = asyncio.get_running_loop().time() + settings.request_deadline_seconds

    try:
        if not chat.stream:
            completion = await until_disconnect(request.receive, provider.complete(call), deadline)
            return JSONResponse(_completion_body(reply, completion), headers=headers)

        # Wait for real output before answering 200, so an early failure keeps its own status.
        deltas = provider.stream(call)
        try:
            first = await until_disconnect(request.receive, _next(deltas), deadline)
        except BaseException:
            await deltas.aclose()
            raise
        if first is None:
            raise ProviderError(model.provider, FailureKind.INVALID_RESPONSE)
        events = _events(
            reply,
            first,
            deltas,
            provider=model.provider,
            include_usage=chat.include_usage,
            deadline=deadline,
        )
        return EventStream(events, headers)
    except ClientDisconnectedError:
        log.info("client_disconnected streaming=%s", chat.stream)
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except TimeoutError:
        failure = ProviderError(model.provider, FailureKind.TIMEOUT)
        _log_failure(failure, streaming=chat.stream)
        raise to_gateway_error(failure) from None
    except ProviderError as error:
        _log_failure(error, streaming=chat.stream)
        raise to_gateway_error(error) from None
