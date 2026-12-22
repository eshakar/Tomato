"""POST /v1/chat/completions: from the cache or a model, always in OpenAI's format."""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from apps.gateway.cache import Draft, SemanticCache
from apps.gateway.chat_request import read_chat_request
from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.dispatch import Dispatcher
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import SafeChatRequest, guard
from apps.gateway.health import Permit, ProviderHealth
from apps.gateway.metering import Billing
from apps.gateway.prompts import apply_prompt
from apps.gateway.providers.types import (
    Completion,
    Delta,
    FailureKind,
    Provider,
    ProviderError,
    ToolCallDelta,
    Usage,
)
from apps.gateway.routing import parse_chaos, plan_route
from apps.gateway.shadow import Production, Shadow
from apps.gateway.structured import OutputContract, run_structured
from apps.gateway.traces import CLIENT_CLOSED_REQUEST, Trace
from shared.catalog import Catalog, ModelSpec
from shared.config import GatewaySettings
from shared.providers import ProviderName
from shared.teams import RouteStrategy

log = logging.getLogger(__name__)
DEADLINE = "gateway_deadline"  # marks our own time limit, which is not the provider's fault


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


def _json(body: dict[str, Any]) -> str:
    """Readable text, or escaped if a model wrote half a character, which UTF-8 does not have."""
    whole = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    try:
        whole.encode()
    except UnicodeEncodeError:
        return json.dumps(body, separators=(",", ":"))
    return whole


def _event(body: dict[str, Any]) -> str:
    return f"data: {_json(body)}\n\n"


class CompletionResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return _json(content).encode()


def _usage(usage: Usage) -> dict[str, Any]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.prompt_tokens + usage.completion_tokens,
        "prompt_tokens_details": {
            "cached_tokens": usage.cached_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
        },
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

    def __init__(
        self,
        events: AsyncGenerator[str],
        headers: dict[str, str],
        cleanup: Callable[[], Awaitable[None]],
        on_disconnect: Callable[[], None],
    ) -> None:
        self.status_code = 200
        self.background = None
        self.body = b""
        self._events = events
        self._cleanup = cleanup
        self._on_disconnect = on_disconnect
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
                self._on_disconnect()
        finally:
            sending.cancel()
            gone.cancel()
            await asyncio.gather(sending, gone, return_exceptions=True)
            await self._events.aclose()
            # Closing a generator that never started does nothing, so close its source as well.
            await self._cleanup()


async def _replay(completion: Completion) -> AsyncGenerator[Delta]:
    """A reply that had to be checked as a whole, in the form of a stream."""
    calls = tuple(completion.tool_calls)
    yield Delta(content=completion.content, refusal=completion.refusal, tool_calls=calls)
    yield Delta(finish_reason=completion.finish_reason)
    if completion.usage:
        yield Delta(usage=completion.usage)


async def _events(
    reply: Reply,
    first: Delta,
    deltas: AsyncIterator[Delta],
    *,
    provider: ProviderName,
    include_usage: bool,
    deadline: float,
    on_failure: Callable[[ProviderError, str], Awaitable[None]],
    on_success: Callable[[Completion], None],
) -> AsyncGenerator[str]:
    # With include_usage, OpenAI puts "usage": null on every chunk except the last.
    extra = {"usage": None} if include_usage else {}

    def choice(delta: dict[str, Any], finish: str | None = None) -> str:
        item = {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
        return reply.chunk([item], **extra)

    draft = Draft()
    try:
        yield choice({"role": "assistant", "content": None if first.tool_calls else ""})
        delta: Delta | None = first
        while delta is not None:
            draft.add(delta)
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
                delta = await anext(deltas, None)
    except (ProviderError, TimeoutError) as error:
        failure = (
            error
            if isinstance(error, ProviderError)
            else ProviderError(provider, FailureKind.TIMEOUT, upstream_code=DEADLINE)
        )
        log.warning(
            "stream_failed provider=%s kind=%s code=%s",
            failure.provider.value,
            failure.kind.value,
            failure.upstream_code,
        )
        body = to_gateway_error(failure).body()
        await on_failure(failure, str(body["code"]))
        # The 200 is already sent, so the stream itself reports the failure. There is no
        # finish_reason and no [DONE]: the answer must not look complete.
        yield _event({"error": body})
        return
    on_success(draft.completion())
    yield "data: [DONE]\n\n"


def _wants_fresh(request: Request) -> bool:
    asked = request.headers.get("cache-control", "").lower()
    return "no-cache" in asked or "no-store" in asked


async def _respond(
    chat: SafeChatRequest,
    model: ModelSpec,
    completion: Completion,
    headers: dict[str, str],
    deadline: float,
    trace: Trace,
) -> Response:
    """Sends a reply that is already complete, as a stream if the client asked for one."""
    reply = Reply(model.id)
    trace.answered(completion)
    if not chat.stream:
        return CompletionResponse(_completion_body(reply, completion), headers=headers)

    async def nothing_to_report(failure: ProviderError, code: str) -> None:
        pass

    source = _replay(completion)
    events = _events(
        reply,
        await anext(source),
        source,
        provider=model.provider,
        include_usage=chat.include_usage,
        deadline=deadline,
        on_failure=nothing_to_report,
        on_success=lambda _: trace.completed(),
    )
    return EventStream(events, headers, cleanup=source.aclose, on_disconnect=trace.client_left)


async def create_chat_completion(
    request: Request,
    team: TeamContext,
    *,
    settings: GatewaySettings,
    catalog: Catalog,
    directory: TeamDirectory,
    providers: dict[ProviderName, Provider],
    health: ProviderHealth,
    billing: Billing,
    cache: SemanticCache,
    trace: Trace,
    shadow: Shadow | None = None,
) -> Response:
    deadline = asyncio.get_running_loop().time() + settings.request_deadline_seconds
    chaos = parse_chaos(request.headers.get("x-tomato-chaos"), enabled=settings.eval_enabled)
    try:
        received = await read_chat_request(request, settings.max_request_bytes)
    except ClientDisconnect:
        trace.client_left()
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    trace.streamed = received.stream
    strict = received.tomato is not None and received.tomato.strict_model
    complete, prompt = await apply_prompt(received, team, directory)
    trace.prompt_version = prompt.label if prompt else None
    trace.exposure = prompt.exposure if prompt else None
    chat, redactor = await guard(complete, team.config.blocked_topics)
    trace.redactions = dict(redactor.counts)
    if chat.output_limit is None:
        chat = chat.changed(max_completion_tokens=settings.default_max_output_tokens)
    wanted = chat.response_format and chat.response_format.json_schema
    contract = OutputContract(wanted.schema_) if wanted else None
    strategy = team.config.route_strategy
    by_speed = strategy is RouteStrategy.FASTEST
    route = plan_route(
        catalog,
        chat,
        strategy=strategy,
        allowed=team.config.allowed_models,
        measured_ttft_ms=await health.first_token_ms(list(catalog.models)) if by_speed else {},
        today=datetime.now(UTC).date(),
        chaos=chaos,
        strict=strict,
    )
    trace.route = route
    mode = {"X-Tomato-Provider-Mode": settings.provider_mode.value}
    if prompt:
        mode["X-Tomato-Prompt"] = prompt.label
        if prompt.exposure:
            mode["X-Tomato-Experiment"] = prompt.exposure.header()
    if redactor.counts:
        found = sorted(redactor.counts.items())
        mode["X-Tomato-Redactions"] = ", ".join(f"{kind}={count}" for kind, count in found)
    seen = await cache.look_up(
        chat,
        team,
        route,
        personal_data=bool(redactor.counts),
        declined=_wants_fresh(request),
        locale=request.headers.get("accept-language", "").strip().lower()[:100],
        prompt=prompt,
    )
    mode["X-Tomato-Cache"] = seen.header()

    def copy(model: ModelSpec, completion: Completion, ms: int, *, cached: bool = False) -> None:
        """Offers the finished answer's request to shadow traffic. Never waits."""
        if shadow is None:
            return
        production = Production(request.state.request_id, model, completion, ms, chat.stream)
        shadow.offer(team, chat, production, cached=cached, chaos=chaos is not None)

    trace.cache = seen
    # Traces can be lost in an outage, so the decision is in the log as well.
    record = {"request_id": request.state.request_id, "cache": seen.record()}
    if seen.completion:
        log.info("route %s", json.dumps(record | route.record()))
        trace.model = model = route.ranked[0]
        headers = {"X-Tomato-Provider": model.provider.value, **mode, **route.headers()}
        copy(model, seen.completion, 0, cached=True)
        return await _respond(chat, model, seen.completion, headers, deadline, trace)
    meter = billing.meter(team, request.state.request_id)
    dispatcher = Dispatcher(providers, health, settings, meter)
    try:
        work = (
            run_structured(dispatcher, route, chat, contract, redactor, deadline)
            if contract
            else dispatcher.run(route, chat, deadline)
        )
        answer = await until_disconnect(request.receive, work, deadline)
    except ClientDisconnectedError:
        log.info("client_disconnected streaming=%s", chat.stream)
        trace.client_left()
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except (TimeoutError, ProviderError, GatewayError) as error:
        if isinstance(error, TimeoutError):
            error = GatewayError(
                504, "provider_timeout", "The model provider took too long.", type_="server_error"
            )
        elif isinstance(error, ProviderError):
            error = to_gateway_error(error)
        error.headers = (error.headers or {}) | route.headers() | mode
        raise error from None
    finally:
        log.info("route %s", json.dumps(record | route.record()))

    answered_at = time.perf_counter()
    first_ms = route.attempts[-1].duration_ms or 0 if route.attempts else 0
    trace.model = model = answer.model
    headers = {"X-Tomato-Provider": model.provider.value, **mode, **route.headers()}
    if answer.dropped:
        headers["X-Tomato-Dropped-Params"] = ",".join(answer.dropped)
    if answer.completion:
        cache.keep(seen, model, answer.completion)
        copy(model, answer.completion, first_ms)
        return await _respond(chat, model, answer.completion, headers, deadline, trace)
    if answer.first is None or answer.rest is None:
        raise RuntimeError("a stream needs its first output")

    async def failed_midway(failure: ProviderError, code: str) -> None:
        ours = failure.upstream_code == DEADLINE
        trace.stream_failed("deadline" if ours else failure.kind.value, code)
        if not ours:
            await health.failed(model, Permit(allowed=True))

    def finished(completion: Completion) -> None:
        trace.completed()
        trace.answered(completion)
        cache.keep(seen, model, completion)
        # For a stream, the attempt measured its first output; the rest came after that.
        copy(model, completion, first_ms + round((time.perf_counter() - answered_at) * 1000))

    events = _events(
        Reply(model.id),
        answer.first,
        answer.rest,
        provider=model.provider,
        include_usage=chat.include_usage,
        deadline=deadline,
        on_failure=failed_midway,
        on_success=finished,
    )
    return EventStream(events, headers, cleanup=answer.rest.aclose, on_disconnect=trace.client_left)
