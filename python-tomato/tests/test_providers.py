"""Adapters against scripted upstreams: what they send, and how they normalise what comes back."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from apps.gateway.chat_request import parse_chat_request
from apps.gateway.providers.compatible import CompatibleProvider, sse_data
from apps.gateway.providers.gemini import PLACEHOLDER_SIGNATURE, GeminiProvider
from apps.gateway.providers.groq import GroqProvider
from apps.gateway.providers.pool import POOLS, SplitTransport
from apps.gateway.providers.registry import build_providers
from apps.gateway.providers.types import Delta, FailureKind, ProviderCall, ProviderError, Usage
from shared.catalog import Catalog, load_catalog
from shared.config import GatewaySettings, ProviderMode

CATALOG = load_catalog()
CANARY = "canary-prompt-text"
WEATHER = {"type": "function", "function": {"name": "weather", "parameters": {"default": None}}}
Handler = Callable[[httpx.Request], httpx.Response]


def call(model: str = "openai/gpt-oss-20b", **body: Any) -> ProviderCall:
    spec = CATALOG.find(model)
    assert spec
    request = {"messages": [{"role": "user", "content": CANARY}]} | body
    return ProviderCall(spec, parse_chat_request(json.dumps(request).encode()).payload_for(spec)[0])


def adapter(kind: type[CompatibleProvider], handler: Handler) -> CompatibleProvider:
    transport = httpx.MockTransport(handler)
    return kind(httpx.AsyncClient(base_url="http://upstream/", transport=transport))


def replying(*events: Any, done: bool = True) -> Handler:
    lines = [f"data: {json.dumps(event)}\n\n" for event in events]
    text = "".join(lines) + ("data: [DONE]\n\n" if done else "")
    return lambda _: httpx.Response(200, content=text.encode())


def chunk(finish: str | None = None, **delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


async def collect(provider: CompatibleProvider, request: ProviderCall) -> list[Delta]:
    return [delta async for delta in provider.stream(request)]


# Outgoing bodies


async def sent_by(kind: type[CompatibleProvider], request: ProviderCall) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(http_request.content))
        choice = {"message": {"content": "x"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice]})

    await adapter(kind, handler).complete(request)
    return seen[0]


TOOL_HISTORY = [
    {"role": "developer", "content": "Be brief."},
    {"role": "user", "content": "Weather?"},
    {
        "role": "assistant",
        "content": None,
        "refusal": None,  # the SDK sends these nulls back
        "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "weather", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "weather", "arguments": "{}"}},
        ],
    },
    {"role": "tool", "tool_call_id": "a", "content": "sun"},
    {"role": "tool", "tool_call_id": "b", "content": "rain"},
]


async def test_groq_body() -> None:
    history = json.loads(json.dumps(TOOL_HISTORY))
    history[2]["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "s"}}
    history[1]["name"] = "customer"  # Groq refuses messages[].name with a 400
    body = await sent_by(
        GroqProvider, call(messages=history, tools=[WEATHER], max_tokens=50, temperature=0.2)
    )
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["include_reasoning"] is False, "gpt-oss reasoning text is never passed on"
    assert "store" not in body and "reasoning_effort" not in body
    assert body["max_completion_tokens"] == 50 and "max_tokens" not in body
    assert body["temperature"] == 0.2
    assert "extra_content" not in json.dumps(body)
    assert not any("name" in message for message in body["messages"])
    assert body["messages"][0]["role"] == "system", "developer is not documented by Groq"
    assert "refusal" not in body["messages"][2]
    assert body["tools"][0]["function"]["parameters"] == {"default": None}, "schema was altered"


async def test_gemini_body_uses_a_placeholder_only_for_missing_signatures() -> None:
    request = call("gemini-3.5-flash-lite", messages=TOOL_HISTORY, max_tokens=50, temperature=0.2)
    body = await sent_by(GeminiProvider, request)
    assert (body["max_tokens"], body["temperature"]) == (50, 0.2)
    assert [m["role"] for m in body["messages"][:2]] == ["system", "user"]
    first, second = body["messages"][2]["tool_calls"]
    assert first["extra_content"]["google"]["thought_signature"] == PLACEHOLDER_SIGNATURE
    assert "extra_content" not in second, "only the first parallel call carries one"

    signed = json.loads(json.dumps(TOOL_HISTORY))
    signed[2]["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "real"}}
    body = await sent_by(GeminiProvider, call("gemini-3.5-flash-lite", messages=signed))
    kept = body["messages"][2]["tool_calls"][0]["extra_content"]
    assert kept == {"google": {"thought_signature": "real"}}


# Incoming streams


async def test_openai_tool_arguments_arrive_in_fragments_with_a_stable_index() -> None:
    def part(index: int, arguments: str, **extra: Any) -> dict[str, Any]:
        function = {"arguments": arguments} | extra.pop("function", {})
        return {"index": index, "function": function, **extra}

    provider = adapter(
        GroqProvider,
        replying(
            chunk(tool_calls=[part(0, "", id="c1", function={"name": "weather"})]),
            chunk(tool_calls=[part(0, '{"ci')]),
            chunk(tool_calls=[part(1, "", id="c2", function={"name": "time"})]),
            chunk(tool_calls=[part(0, 'ty":1}'), part(1, "{}")]),
            chunk("tool_calls"),
            {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4}},
        ),
    )
    deltas = await collect(provider, call(tools=[WEATHER]))
    calls = [c for d in deltas for c in d.tool_calls]
    assert [(c.index, c.id, c.name) for c in calls if c.id] == [
        (0, "c1", "weather"),
        (1, "c2", "time"),
    ]
    assert "".join(c.arguments for c in calls if c.index == 0) == '{"city":1}'
    assert "".join(c.arguments for c in calls if c.index == 1) == "{}"
    assert deltas[-2].finish_reason == "tool_calls"
    assert deltas[-1].usage == Usage(3, 4)


async def test_gemini_parallel_calls_without_ids_become_separate_calls() -> None:
    def whole(name: str, **extra: Any) -> dict[str, Any]:
        return {"index": 0, "id": "", "function": {"name": name, "arguments": "{}"}, **extra}

    signature = {"extra_content": {"google": {"thought_signature": "sig"}}}
    running_usage = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
    final_usage = {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 34}
    provider = adapter(
        GeminiProvider,
        replying(
            chunk(tool_calls=[whole("weather", **signature)]) | {"usage": running_usage},
            chunk("STOP", tool_calls=[whole("time")]) | {"usage": final_usage},
        ),
    )
    deltas = await collect(provider, call("gemini-3.5-flash-lite", tools=[WEATHER]))
    calls = [c for d in deltas for c in d.tool_calls]
    assert [(c.index, c.name, c.signature) for c in calls] == [
        (0, "weather", "sig"),
        (1, "time", None),
    ]
    ids = [c.id for c in calls]
    assert all(i and i.startswith("call_") for i in ids) and len(set(ids)) == 2
    assert [d.finish_reason for d in deltas if d.finish_reason] == ["tool_calls"]
    # Only the last running total counts, and thinking hidden in it is billed as output.
    assert [d.usage for d in deltas if d.usage] == [Usage(5, 29, reasoning_tokens=20)]


async def test_sse_parsing_survives_awkward_chunk_boundaries() -> None:
    events = ['{"a":"\u2028\u0085नमस्ते"}', "two\nlines", "[DONE]"]
    text = f": comment\r\n\r\ndata: {events[0]}\r\n\r\ndata: two\ndata: lines\n\ndata:[DONE]"
    raw = text.encode()

    async def one_byte_at_a_time() -> AsyncIterator[bytes]:
        for i in range(len(raw)):
            yield raw[i : i + 1]

    assert [event async for event in sse_data(one_byte_at_a_time())] == events


# Failures


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("status", "body", "kind", "code"),
    [
        (
            400,
            {"error": {"code": "bad_value", "message": CANARY}},
            FailureKind.REJECTED,
            "bad_value",
        ),
        (
            400,
            [{"error": {"status": "INVALID_ARGUMENT"}}],
            FailureKind.REJECTED,
            "INVALID_ARGUMENT",
        ),
        (400, {"error": {"message": "API key not valid."}}, FailureKind.CREDENTIALS, None),
        *(
            (
                400,
                {"error": {"code": code, "failed_generation": CANARY}},
                FailureKind.INVALID_RESPONSE,
                code,
            )
            for code in ("tool_use_failed", "output_parse_failed", "json_validate_failed")
        ),
        (401, {"error": {"code": f"{CANARY} !"}}, FailureKind.CREDENTIALS, None),
        (404, "not json", FailureKind.MODEL_NOT_FOUND, None),
        (429, {}, FailureKind.RATE_LIMITED, None),
        (500, [], FailureKind.UNAVAILABLE, None),
        (503, "", FailureKind.UNAVAILABLE, None),
        (302, "", FailureKind.INVALID_RESPONSE, None),
    ],
)
async def test_error_statuses_are_classified_without_their_text(
    streaming: bool, status: int, body: Any, kind: FailureKind, code: str | None
) -> None:
    provider = adapter(
        GroqProvider,
        lambda _: httpx.Response(status, json=body, headers={"Retry-After": "7"}),
    )
    with pytest.raises(ProviderError) as caught:
        await (collect(provider, call()) if streaming else provider.complete(call()))
    error = caught.value
    assert (error.kind, error.status, error.upstream_code) == (kind, status, code)
    assert error.retry_after == 7
    assert CANARY not in repr(vars(error)) + str(error)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (httpx.ConnectError("x"), FailureKind.CONNECTION),
        (httpx.ReadTimeout("x"), FailureKind.TIMEOUT),
        (httpx.RemoteProtocolError("x"), FailureKind.CONNECTION),
    ],
)
async def test_network_failures_are_classified(
    streaming: bool, failure: httpx.HTTPError, kind: FailureKind
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise failure

    provider = adapter(GroqProvider, handler)
    with pytest.raises(ProviderError) as caught:
        await (collect(provider, call()) if streaming else provider.complete(call()))
    assert caught.value.kind is kind


@pytest.mark.parametrize("body", [{}, {"choices": []}, {"choices": [{}]}, [], "text"])
async def test_malformed_success_is_an_invalid_response(body: Any) -> None:
    provider = adapter(GroqProvider, lambda _: httpx.Response(200, json=body))
    with pytest.raises(ProviderError) as caught:
        await provider.complete(call())
    assert caught.value.kind is FailureKind.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("handler", "kind"),
    [
        (replying(chunk(content="half"), done=False), FailureKind.CONNECTION),
        (replying(chunk(content="half")), FailureKind.CONNECTION),
        (replying(chunk(content="half"), {"error": {"code": "x"}}), FailureKind.UNAVAILABLE),
        (replying(chunk(content="half"), "text"), FailureKind.INVALID_RESPONSE),
    ],
)
async def test_a_stream_that_ends_early_is_never_reported_as_finished(
    handler: Handler, kind: FailureKind
) -> None:
    seen: list[Delta] = []
    with pytest.raises(ProviderError) as caught:
        async for delta in adapter(GroqProvider, handler).stream(call()):
            seen.append(delta)
    assert caught.value.kind is kind
    assert seen == [Delta(content="half")]


def events(*parts: Any) -> bytes:
    return "".join(f"data: {json.dumps(part)}\n\n" for part in parts).encode()


async def test_the_body_is_read_to_its_end_so_the_connection_can_be_used_again() -> None:
    # httpx closes a connection whose response was not read to the end.
    ended: list[bool] = []

    async def body() -> AsyncIterator[bytes]:
        yield events(chunk(content="hi"), chunk("stop")) + b"data: [DONE]\n\n"
        yield events(chunk(content="late"))  # nothing after [DONE] is used
        ended.append(True)

    provider = adapter(GroqProvider, lambda _: httpx.Response(200, content=body()))
    assert await collect(provider, call()) == [Delta(content="hi"), Delta(finish_reason="stop")]
    assert ended


async def test_a_body_that_goes_on_after_done_is_not_waited_for() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield events(chunk(content="hi"), chunk("stop")) + b"data: [DONE]\n\n"
        await asyncio.sleep(60)
        yield b""

    provider = adapter(GroqProvider, lambda _: httpx.Response(200, content=body()))
    began = time.monotonic()
    assert await collect(provider, call()) == [Delta(content="hi"), Delta(finish_reason="stop")]
    assert time.monotonic() - began < 2


# Catalogue


def test_catalogue_refuses_ambiguous_names_and_a_missing_provider() -> None:
    data = CATALOG.model_dump(mode="json")
    clash = json.loads(json.dumps(data))
    clash["models"][1]["aliases"] = ["openai/gpt-oss-20b"]
    with pytest.raises(ValueError, match="share a name"):
        Catalog.model_validate(clash)
    data["models"] = [m for m in data["models"] if m["provider"] == "groq"]
    with pytest.raises(ValueError, match="no model for: gemini"):
        Catalog.model_validate(data)


# Connection pools


class Recording(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.seen = 0
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen += 1
        return httpx.Response(200)

    async def aclose(self) -> None:
        self.closed = True


async def test_calls_take_turns_across_small_pools() -> None:
    # httpcore checks every pooled connection whenever a request starts or ends, so one large
    # pool costs time that grows with the square of its size.
    parts = [Recording() for _ in range(4)]
    async with httpx.AsyncClient(transport=SplitTransport(parts), base_url="http://x/") as client:
        for _ in range(10):
            await client.get("/")
    assert [part.seen for part in parts] == [3, 3, 2, 2]
    assert all(part.closed for part in parts)


def test_real_providers_get_split_pools_of_the_same_total_size() -> None:
    key = SecretStr("test-only")
    settings = GatewaySettings.model_construct(
        provider_mode=ProviderMode.REAL, groq_api_key=key, gemini_api_key=key
    )
    for provider in build_providers(settings).values():
        transport = provider._client._transport  # type: ignore[attr-defined]
        assert isinstance(transport, SplitTransport)
        pools = [part._pool for part in transport.parts]  # type: ignore[attr-defined]
        assert len(pools) == POOLS
        assert sum(pool._max_connections for pool in pools) == 200
