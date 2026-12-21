"""POST /v1/chat/completions over real HTTP, with fixture and scripted upstreams.

Authentication is replaced here to keep these tests off the database. The public SDK check and
tests/test_teams.py cover the real key check.
"""

import asyncio
import json
import logging
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from openai import APIError, OpenAI
from starlette.responses import JSONResponse, Response, StreamingResponse

from apps.gateway.app import authenticate, create_app
from apps.gateway.directory import TeamContext
from shared.config import GatewaySettings
from shared.teams import TeamConfig, TeamKind
from tests.conftest import serve

HELLO: Any = [{"role": "user", "content": "canary-prompt hello"}]
Start = Callable[..., str]


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> Iterator[Start]:
    servers = []

    def run(allowed: list[str] | None = None, **env: str) -> str:
        defaults = {
            "TOMATO_DATABASE_URL": "postgresql+asyncpg://nobody@127.0.0.1:1/none",
            "TOMATO_REDIS_URL": "redis://127.0.0.1:1/0",
            "TOMATO_PORT": "8000",
        }
        for name, value in (defaults | env).items():
            monkeypatch.setenv(name, value)
        app = create_app(GatewaySettings())
        team = TeamContext(
            team_id=uuid.uuid4(),
            team_name="t",
            team_kind=TeamKind.STANDARD,
            key_id=uuid.uuid4(),
            key_prefix="tmt_test",
            config_version=1,
            config=TeamConfig(allowed_models=allowed or []),
            valid_until=None,
        )
        app.dependency_overrides[authenticate] = lambda: team
        server, url = serve(app, lifespan="off")
        servers.append(server)
        return url

    yield run
    for server in servers:
        server.should_exit = True


@dataclass
class Upstream:
    """A scripted provider that records what it received and whether we hung up on it."""

    url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    reply: Callable[[], Response] = lambda: JSONResponse({}, 500)
    disconnected: threading.Event = field(default_factory=threading.Event)

    def stream(self, *events: Any, then_hang: bool = False) -> None:
        async def body() -> AsyncIterator[str]:
            try:
                for event in events:
                    yield event if isinstance(event, str) else f"data: {json.dumps(event)}\n\n"
                if then_hang:
                    await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.disconnected.set()
                raise

        self.reply = lambda: StreamingResponse(body(), media_type="text/event-stream")


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    app = FastAPI()
    state = Upstream()

    @app.post("/chat/completions", response_model=None)
    async def completions(request: Request) -> Response:
        state.requests.append(await request.json())
        if state.requests[-1].get("stop") == "hang":
            while not await request.is_disconnected():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
            state.disconnected.set()
        return state.reply()

    server, state.url = serve(app)
    yield state
    server.should_exit = True


def real_mode(upstream: Upstream) -> dict[str, str]:
    return {
        "TOMATO_PROVIDER_MODE": "real",
        "TOMATO_OPENAI_BASE_URL": upstream.url,
        "TOMATO_GEMINI_BASE_URL": upstream.url,
        "OPENAI_API_KEY": "canary-openai-key",
        "GEMINI_API_KEY": "canary-gemini-key",
    }


def post(url: str, **body: Any) -> httpx.Response:
    body = {"model": "auto", "messages": HELLO} | body
    return httpx.post(f"{url}/v1/chat/completions", json=body, timeout=20, trust_env=False)


def content(text: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


# Contract


def test_the_exact_contract_request(start: Start) -> None:
    body = {"model": "auto", "messages": [{"role": "user", "content": "Reply with OK"}]}
    reply = post(start(), **body, stream=False)
    assert reply.status_code == 200
    data = reply.json()
    assert set(data) == {"id", "object", "created", "model", "choices", "usage"}
    assert (data["object"], data["model"]) == ("chat.completion", "gpt-6-luna")
    assert "[fixture:openai]" in data["choices"][0]["message"]["content"]
    assert reply.headers["x-tomato-provider-mode"] == "fixture"
    assert reply.headers["x-request-id"].startswith("req_")


def test_stream_framing(start: Start) -> None:
    reply = post(start(), stream=True, stream_options={"include_usage": True})
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert "content-length" not in reply.headers
    events = reply.text.split("\n\n")
    assert events[-2:] == ["data: [DONE]", ""]
    chunks = [json.loads(event.removeprefix("data: ")) for event in events[:-2]]
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert len({(c["id"], c["created"], c["model"]) for c in chunks}) == 1
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["total_tokens"] > 0


def test_structured_output_and_dropped_hints(start: Start) -> None:
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    url = start()
    reply = post(
        url,
        temperature=0,
        response_format={"type": "json_schema", "json_schema": {"name": "r", "schema": schema}},
    )
    assert json.loads(reply.json()["choices"][0]["message"]["content"]) == {"ok": True}
    assert reply.headers["x-tomato-dropped-params"] == "temperature"
    gemini = post(url, model="gemini-3.8-flash", temperature=0)
    assert gemini.headers["x-tomato-provider"] == "gemini"
    assert "x-tomato-dropped-params" not in gemini.headers


@pytest.mark.parametrize(
    ("body", "code", "param"),
    [
        ({"messages": []}, "invalid_value", "messages"),
        ({"messages": [{"role": "robot", "content": "x"}]}, "invalid_value", "messages.0"),
        ({"messages": [{"role": "user"}]}, "invalid_value", "messages.0.content"),
        ({"messages": [{"role": "assistant"}]}, "invalid_value", "messages.0"),
        (
            {"messages": [{"role": "tool", "tool_call_id": "x", "content": "y"}]},
            "invalid_value",
            None,
        ),
        ({"n": 2}, "invalid_value", "n"),
        ({"logprobs": True}, "unsupported_value", "logprobs"),
        ({"functions": [{"name": "f"}]}, "unsupported_value", "functions"),
        ({"made_up": 1}, "invalid_value", "made_up"),
        ({"temperature": 3}, "invalid_value", "temperature"),
        ({"tool_choice": "required"}, "invalid_value", None),
        ({"response_format": {"type": "json_schema"}}, "invalid_value", "response_format"),
        ({"reasoning_effort": "extreme"}, "no_compatible_model", None),
    ],
)
def test_bad_requests_name_the_field_but_never_the_value(
    start: Start, body: dict[str, Any], code: str, param: str | None
) -> None:
    reply = post(start(), **body)
    assert reply.status_code == 400, reply.text
    error = reply.json()["error"]
    assert (error["code"], error["param"]) == (code, param), error
    assert "canary" not in reply.text


def test_images_are_refused_by_name(start: Start) -> None:
    image = {"type": "image_url", "image_url": {"url": "data:canary"}}
    reply = post(start(), messages=[{"role": "user", "content": [image]}])
    assert reply.status_code == 400
    assert "content" in reply.json()["error"]["param"] and "canary" not in reply.text


def test_harmless_extras_and_nulls_are_accepted(start: Start) -> None:
    extras = {"user": "u", "store": True, "metadata": {"a": "b"}, "logprobs": False, "n": 1}
    assert post(start(), **extras, tools=None, stop=None, seed=None).status_code == 200


def test_invalid_json_and_oversized_bodies(start: Start) -> None:
    url = start(TOMATO_MAX_REQUEST_BYTES="1024") + "/v1/chat/completions"
    broken = httpx.post(url, content=b"{", trust_env=False)
    assert (broken.status_code, broken.json()["error"]["code"]) == (400, "invalid_json")
    huge = httpx.post(url, content=b"x" * 5000, trust_env=False)
    assert (huge.status_code, huge.json()["error"]["code"]) == (413, "request_too_large")


# Upstream failures


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("upstream_status", "status", "code"),
    [
        (400, 400, "provider_rejected_request"),
        (401, 502, "provider_misconfigured"),
        (429, 503, "provider_rate_limited"),
        (500, 502, "provider_unavailable"),
    ],
)
def test_failures_before_any_output_keep_their_status_and_hide_details(
    start: Start,
    upstream: Upstream,
    caplog: pytest.LogCaptureFixture,
    stream: bool,
    upstream_status: int,
    status: int,
    code: str,
) -> None:
    body = {"error": {"message": "canary-prompt canary-openai-key"}}
    upstream.reply = lambda: JSONResponse(body, upstream_status)
    with caplog.at_level(logging.DEBUG):
        reply = post(start(**real_mode(upstream)), stream=stream)
    assert (reply.status_code, reply.json()["error"]["code"]) == (status, code)
    assert "canary" not in reply.text
    ours = [r.getMessage() for r in caplog.records if r.name.startswith(("apps", "shared"))]
    assert any("provider_failed" in line for line in ours)
    assert "canary" not in " ".join(ours)


def test_failure_after_output_ends_the_stream_with_an_error(
    start: Start, upstream: Upstream
) -> None:
    upstream.stream(content("par"), content("tial"))  # ends with no finish_reason
    url = start(**real_mode(upstream))
    reply = post(url, stream=True)
    assert reply.status_code == 200
    assert reply.text.count("tial") == 1
    assert "[DONE]" not in reply.text and '"finish_reason":"stop"' not in reply.text
    last = json.loads(reply.text.strip().split("\n\n")[-1].removeprefix("data: "))
    assert last["error"]["code"] == "provider_unavailable"

    client = OpenAI(base_url=f"{url}/v1", api_key="x", max_retries=0)
    with pytest.raises(APIError):  # so SDK users see an exception, not a short answer
        list(client.chat.completions.create(model="auto", messages=HELLO, stream=True))


@pytest.mark.parametrize("stream", [False, True])
def test_the_deadline_covers_the_whole_request(
    start: Start, upstream: Upstream, stream: bool
) -> None:
    url = start(**real_mode(upstream), TOMATO_REQUEST_DEADLINE_SECONDS="0.5")
    reply = post(url, stream=stream, stop="hang")
    assert (reply.status_code, reply.json()["error"]["code"]) == (504, "provider_timeout")
    assert upstream.disconnected.wait(5), "the upstream call was left running"


# Cancellation


def test_closing_a_stream_closes_the_upstream_connection(start: Start, upstream: Upstream) -> None:
    upstream.stream(content("one"), content("two"), then_hang=True)
    client = OpenAI(base_url=f"{start(**real_mode(upstream))}/v1", api_key="x", max_retries=0)
    stream = client.chat.completions.create(model="auto", messages=HELLO, stream=True)
    seen = [next(iter(stream)) for _ in range(2)]
    assert seen[1].choices[0].delta.content == "one", "output was buffered"
    assert not upstream.disconnected.is_set()
    stream.close()
    assert upstream.disconnected.wait(5), "the upstream call was left running"


@pytest.mark.parametrize("stream", [False, True])
def test_leaving_before_any_output_cancels_the_upstream_call(
    start: Start, upstream: Upstream, stream: bool
) -> None:
    url = start(**real_mode(upstream)) + "/v1/chat/completions"
    body = {"messages": HELLO, "stop": "hang", "stream": stream}
    with pytest.raises(httpx.ReadTimeout):
        httpx.post(url, json=body, timeout=0.5, trust_env=False)
    assert upstream.disconnected.wait(5), "the upstream call was left running"


# What leaves the gateway


def test_usage_is_always_requested_but_only_shown_on_request(
    start: Start, upstream: Upstream
) -> None:
    finish = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    usage = {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    upstream.stream(content("hi"), finish, usage, "data: [DONE]\n\n")
    reply = post(start(**real_mode(upstream)), stream=True, user="canary-user")
    assert upstream.requests[0]["stream_options"] == {"include_usage": True}
    assert "usage" not in reply.text
    assert "canary-user" not in json.dumps(upstream.requests[0])


def test_missing_usage_is_null_not_a_guess(start: Start, upstream: Upstream) -> None:
    choice = {"message": {"content": "hi"}, "finish_reason": "stop"}
    upstream.reply = lambda: JSONResponse({"choices": [choice]})
    assert post(start(**real_mode(upstream))).json()["usage"] is None
