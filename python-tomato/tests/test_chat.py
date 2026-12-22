"""POST /v1/chat/completions over real HTTP, with fixture and scripted upstreams.

Authentication and the ledger are replaced here to keep these tests off the database.
tests/test_metering.py and tests/test_teams.py cover the real ones.
"""

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import APIError, OpenAI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.responses import JSONResponse, Response

from apps.gateway.app import authenticate, create_app
from apps.gateway.cache import SemanticCache
from apps.gateway.directory import TeamContext
from apps.gateway.encoder import EncoderPool
from apps.gateway.health import ProviderHealth
from apps.gateway.metering import Billing
from apps.gateway.ratelimit import RateLimiter
from shared.catalog import DEFAULT_PATH as DEFAULT_CATALOG
from shared.catalog import load_catalog
from shared.config import GatewaySettings
from shared.teams import TeamConfig, TeamKind
from tests.conftest import USAGE, FreeLedger, Upstream, real_mode, serve

HELLO: Any = [{"role": "user", "content": "canary-prompt hello"}]
Start = Callable[..., str]


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, redis_url: str) -> Iterator[Start]:
    servers = []

    def run(allowed: list[str] | None = None, blocked: Any = (), **env: str) -> str:
        defaults = {
            "TOMATO_DATABASE_URL": "postgresql+asyncpg://nobody@127.0.0.1:1/none",
            "TOMATO_REDIS_URL": redis_url,
            "TOMATO_PORT": "8000",
        }
        for name, value in (defaults | env).items():
            monkeypatch.setenv(name, value)
        settings = GatewaySettings()
        app = create_app(settings)
        # Its own keys, so one test's failures cannot open a breaker for another.
        redis = Redis.from_url(redis_url, decode_responses=True)
        prefix = f"test:{uuid.uuid4().hex}"
        app.state.health = ProviderHealth(redis, settings, prefix=prefix)
        app.state.limiter = RateLimiter(redis, settings, prefix=prefix)
        app.state.cache = SemanticCache(
            create_async_engine(defaults["TOMATO_DATABASE_URL"]),
            EncoderPool(settings.encoder_folder, 1),
            settings,
        )
        app.state.directory = None  # no test here uses a stored prompt
        app.state.shadow = None  # no team here has shadow traffic
        app.state.billing = Billing(FreeLedger(), load_catalog(), settings)
        team = TeamContext(
            team_id=uuid.uuid4(),
            team_name="t",
            team_kind=TeamKind.STANDARD,
            key_id=uuid.uuid4(),
            key_prefix="tmt_test",
            config_version=1,
            config=TeamConfig(rpm=1000, allowed_models=allowed or [], blocked_topics=list(blocked)),
            valid_until=None,
        )
        app.dependency_overrides[authenticate] = lambda: team
        server, url = serve(app, lifespan="off")
        servers.append(server)
        return url

    yield run
    for server in servers:
        server.should_exit = True


def post(url: str, *, chaos: Any = None, **body: Any) -> httpx.Response:
    body = {"model": "auto", "messages": HELLO} | body
    headers = {"X-Tomato-Chaos": f"fail-provider={chaos}"} if chaos else {}
    url = f"{url}/v1/chat/completions"
    return httpx.post(url, json=body, headers=headers, timeout=20, trust_env=False)


def content(text: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


# Contract


def test_the_exact_contract_request(start: Start) -> None:
    body = {"model": "auto", "messages": [{"role": "user", "content": "Reply with OK"}]}
    reply = post(start(), **body, stream=False)
    assert reply.status_code == 200
    data = reply.json()
    assert set(data) == {"id", "object", "created", "model", "choices", "usage"}
    assert (data["object"], data["model"]) == ("chat.completion", "openai/gpt-oss-20b")
    assert "[fixture:groq]" in data["choices"][0]["message"]["content"]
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


def test_structured_output_and_dropped_hints(start: Start, tmp_path: Path) -> None:
    # No model in the catalogue refuses a hint today, so this copy makes gpt-oss-20b refuse one.
    catalog = json.loads(DEFAULT_CATALOG.read_text(encoding="utf-8"))
    for model in catalog["models"]:
        if model["id"] == "openai/gpt-oss-20b":
            model["unsupported_params"] = ["temperature"]
    (tmp_path / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    url = start(TOMATO_CATALOG_PATH=str(tmp_path / "catalog.json"))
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
        (429, 503, "all_providers_unavailable"),
        (500, 503, "all_providers_unavailable"),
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
    body = {"error": {"message": "canary-prompt canary-groq-key"}}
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


# Routing, end to end. tests/test_routing.py covers the details with a controlled clock.


FINISH = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("stream", [False, True])
def test_chaos_falls_back_in_both_directions(start: Start, stream: bool) -> None:
    url = start(TOMATO_EVAL_ENABLED="true")
    for failed, model, answered in (
        ("groq", "openai/gpt-oss-20b", "gemini"),
        ("gemini", "gemini-3.8-flash", "groq"),
    ):
        reply = post(url, chaos=failed, model=model, stream=stream)
        assert (reply.status_code, reply.headers["x-tomato-provider"]) == (200, answered)
        first, second = reply.headers["x-tomato-attempts"].split(", ")
        assert first == f"{failed}/{model}=chaos"
        assert second.startswith(f"{answered}/") and second.endswith("=ok")
    refused = post(url, chaos="azure")
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "invalid_chaos_header")


def test_chaos_has_no_effect_when_evaluation_is_off(start: Start) -> None:
    url = start()
    assert post(url, chaos="groq").headers["x-tomato-provider"] == "groq"
    assert post(url, chaos="azure").status_code == 200


def test_all_down_is_a_503_that_says_so(start: Start) -> None:
    url = start(allowed=["openai/gpt-oss-20b"], TOMATO_EVAL_ENABLED="true")
    reply = post(url, chaos="groq")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "all_providers_unavailable"
    assert reply.headers["x-tomato-attempts"] == "groq/openai/gpt-oss-20b=chaos"


@pytest.mark.parametrize("failure", ["empty stream", "error event", "status"])
def test_a_stream_fails_over_before_output_without_repeating_any(
    start: Start, upstream: Upstream, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    replies: list[Callable[[], None]] = []

    def broken() -> None:
        if failure == "status":
            upstream.reply = lambda: JSONResponse({}, 503)
        elif failure == "error event":
            upstream.stream({"error": {"code": "overloaded"}})
        else:
            upstream.stream({"choices": [{"index": 0, "delta": {"role": "assistant"}}]})

    replies = [broken, lambda: upstream.stream(content("only once"), FINISH)]

    def next_reply() -> Response:
        replies.pop(0)()
        made, upstream.reply = upstream.reply(), next_reply
        return made

    upstream.reply = next_reply
    url = start(**real_mode(upstream))
    with caplog.at_level(logging.INFO):
        reply = post(url, stream=True)
    assert [r["model"] for r in upstream.requests] == [
        "openai/gpt-oss-20b",
        "gemini-3.5-flash-lite",
    ]
    assert reply.text.count("only once") == 1 and reply.text.endswith("data: [DONE]\n\n")
    chunks = [json.loads(e[6:]) for e in reply.text.strip().split("\n\n")[:-1]]
    assert {chunk["model"] for chunk in chunks} == {"gemini-3.5-flash-lite"}
    line = next(m for m in caplog.messages if m.startswith("route "))
    record = json.loads(line.removeprefix("route "))
    assert record["request_id"] == reply.headers["x-request-id"]
    assert [a["outcome"] == "ok" for a in record["attempts"]] == [False, True]
    assert "canary" not in line


def test_streams_that_break_midway_open_the_breaker_but_are_never_replayed(
    start: Start, upstream: Upstream
) -> None:
    upstream.stream(content("half"))
    url = start(allowed=["openai/gpt-oss-20b"], **real_mode(upstream))
    for _ in range(5):
        assert "all_providers" not in post(url, stream=True).text
    assert len(upstream.requests) == 5, "each broken stream was called once"
    assert post(url, stream=True).status_code == 503
    assert len(upstream.requests) == 5, "the open breaker prevented another call"


# Guardrails, end to end. tests/test_guardrails.py covers what is recognised.


PERSONAL = "raj@example.com +91 98765 43210 2345 6789 0124 ABCDE1234F"
RAW = ("raj@", "98765", "6789", "ABCDE1234F")
SCHEMA = {
    "type": "object",
    "properties": {"status": {"enum": ["paid", "due"]}},
    "required": ["status"],
}
AS_JSON: Any = {"type": "json_schema", "json_schema": {"name": "r", "schema": SCHEMA}}


def answers(upstream: Upstream, *texts: str | None, **message: Any) -> None:
    """One complete reply per request, in order, each costing 10 tokens in and 5 out."""
    waiting = list(texts)

    def reply() -> Response:
        choice = {"message": {"content": waiting.pop(0)} | message, "finish_reason": "stop"}
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        return JSONResponse({"choices": [choice], "usage": usage})

    upstream.reply = reply


@pytest.mark.parametrize("model", ["openai/gpt-oss-20b", "gemini-3.8-flash"])
def test_personal_details_never_reach_a_provider_or_the_log(
    start: Start, upstream: Upstream, model: str, caplog: pytest.LogCaptureFixture
) -> None:
    answers(upstream, "Hello [EMAIL_1]")
    arguments = json.dumps({"who": PERSONAL})
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": arguments}}
    function = {"name": "f", "description": PERSONAL, "parameters": {"description": PERSONAL}}
    with caplog.at_level(logging.DEBUG):
        reply = post(
            start(**real_mode(upstream)),
            model=model,
            messages=[
                {"role": "system", "content": PERSONAL},
                {"role": "user", "content": PERSONAL},
                {"role": "assistant", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": arguments},
            ],
            tools=[{"type": "function", "function": function}],
        )
    assert reply.status_code == 200
    assert reply.headers["x-tomato-redactions"] == "aadhaar=6, email=6, pan=6, phone=6"
    sent = json.dumps(upstream.requests)
    logged = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("apps"))
    for raw in RAW:
        assert raw not in sent and raw not in logged


def test_blocked_topics_are_refused_before_any_provider(start: Start, upstream: Upstream) -> None:
    url = start(blocked=["gambling"], **real_mode(upstream))
    ask = [{"role": "user", "content": "How do I place a bet on the final?"}]
    for stream in (False, True):
        reply = post(url, messages=ask, stream=stream)
        assert reply.status_code == 400
        assert reply.json()["error"] == {
            "message": "This request is about a topic that this team does not allow.",
            "type": "policy_violation",
            "param": "messages",
            "code": "blocked_topic",
        }
    assert upstream.requests == []
    answers(upstream, "Pasta")
    ask[0]["content"] = "What is the best bet for a quick dinner?"
    assert post(url, messages=ask).status_code == 200


def test_a_valid_reply_needs_one_generation(start: Start, upstream: Upstream) -> None:
    answers(upstream, '{"status":"paid"}')
    reply = post(start(**real_mode(upstream)), response_format=AS_JSON)
    assert json.loads(reply.json()["choices"][0]["message"]["content"]) == {"status": "paid"}
    assert reply.json()["usage"]["total_tokens"] == 15 and len(upstream.requests) == 1


def test_an_invalid_reply_is_repaired_once_and_both_are_charged(
    start: Start, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    answers(upstream, f'{{"status":"{PERSONAL}"}}', '{"status":"due"}')
    with caplog.at_level(logging.INFO):
        reply = post(start(**real_mode(upstream)), response_format=AS_JSON)
    assert json.loads(reply.json()["choices"][0]["message"]["content"]) == {"status": "due"}
    usage = reply.json()["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (20, 10)
    assert reply.headers["x-tomato-attempts"] == (
        "groq/openai/gpt-oss-20b=invalid_output, groq/openai/gpt-oss-20b=ok"
    )
    first, second = upstream.requests
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert "$.status: breaks the rule 'enum'" in second["messages"][-1]["content"]
    assert second["response_format"] == first["response_format"]
    assert not any(raw in json.dumps(second) for raw in RAW), "the repair is sanitised too"
    line = next(m for m in caplog.messages if m.startswith("route "))
    attempts = json.loads(line.removeprefix("route "))["attempts"]
    assert [a["completion_tokens"] for a in attempts] == [5, 5]


@pytest.mark.parametrize("stream", [False, True])
def test_a_second_invalid_reply_fails_clearly(
    start: Start, upstream: Upstream, stream: bool
) -> None:
    answers(upstream, "canary one", "canary two", '{"status":"paid"}')
    url = start(**real_mode(upstream))
    reply = post(url, response_format=AS_JSON, stream=stream)
    assert (reply.status_code, reply.json()["error"]["code"]) == (502, "invalid_structured_output")
    assert "canary" not in reply.text, "no invalid text, streamed or not"
    assert len(upstream.requests) == 2, "exactly one repair"

    answers(upstream, "bad", "bad", '{"status":"paid"}')
    client = OpenAI(base_url=f"{url}/v1", api_key="x")  # with its normal automatic retries
    with pytest.raises(APIError):
        client.chat.completions.create(
            model="auto",
            messages=HELLO,
            response_format=AS_JSON,
        )
    assert len(upstream.requests) == 4, "the SDK does not repeat the whole exchange"


def test_a_schema_stream_holds_back_everything_until_it_is_valid(
    start: Start, upstream: Upstream
) -> None:
    answers(upstream, "canary not json", '{"status":"paid"}')
    client = OpenAI(base_url=f"{start(**real_mode(upstream))}/v1", api_key="x", max_retries=0)
    chunks = list(
        client.chat.completions.create(
            model="auto",
            messages=HELLO,
            stream=True,
            stream_options={"include_usage": True},
            response_format=AS_JSON,
        )
    )
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == '{"status":"paid"}'
    assert [c.choices[0].finish_reason for c in chunks if c.choices][-1] == "stop"
    assert chunks[-1].usage and chunks[-1].usage.total_tokens == 30


def test_replies_that_are_not_meant_to_match_are_passed_on(
    start: Start, upstream: Upstream
) -> None:
    url = start(**real_mode(upstream))
    answers(upstream, None, refusal="I can't help with that.")
    message = post(url, response_format=AS_JSON).json()["choices"][0]["message"]
    assert message["refusal"] == "I can't help with that."
    call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    answers(upstream, None, tool_calls=[call])
    tools = [{"type": "function", "function": {"name": "f"}}]
    reply = post(url, response_format=AS_JSON, tools=tools, stream=True)
    assert '"finish_reason":"tool_calls"' in reply.text and '"name":"f"' in reply.text
    assert len(upstream.requests) == 2


def test_an_unusable_schema_is_refused_before_any_provider(
    start: Start, upstream: Upstream
) -> None:
    remote = {"$ref": "https://example.com/schema.json"}
    bad = {"type": "json_schema", "json_schema": {"name": "r", "schema": remote}}
    reply = post(start(**real_mode(upstream)), response_format=bad)
    error = reply.json()["error"]
    assert (reply.status_code, error["code"]) == (400, "invalid_json_schema")
    assert error["param"] == "response_format" and upstream.requests == []


def test_chaos_still_applies_to_schema_requests(start: Start) -> None:
    reply = post(start(TOMATO_EVAL_ENABLED="true"), chaos="groq", response_format=AS_JSON)
    assert reply.status_code == 200 and reply.headers["x-tomato-provider"] == "gemini"


@pytest.mark.parametrize("stream", [False, True])
def test_half_a_character_from_a_model_is_escaped(
    start: Start, upstream: Upstream, stream: bool
) -> None:
    """UTF-8 cannot hold it. The answer was paid for, so it must still arrive."""
    broken = "half \ud83c"
    event = {"choices": [{"delta": {"content": broken}, "finish_reason": "stop"}], "usage": USAGE}
    whole = {"choices": [{"message": {"content": broken}, "finish_reason": "stop"}]}
    if stream:
        upstream.stream(event, "data: [DONE]\n\n")
    else:
        body = json.dumps(whole | {"usage": USAGE})
        upstream.reply = lambda: Response(body, media_type="application/json")
    reply = post(start(**real_mode(upstream)), stream=stream)
    assert reply.status_code == 200, reply.text
    assert r"half \ud83c" in reply.text
