"""Drives the public /v1 base URL with the official OpenAI Python SDK, once per provider.

Fixture mode by default, and it refuses to run against real providers. With --live it does the
opposite: it insists on real mode, sends a few small paid requests, and lists what ran.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable
from typing import Any, Literal

import httpx
from openai import APIStatusError, AuthenticationError, BadRequestError, OpenAI
from pydantic import BaseModel

from shared.catalog import load_catalog


class Line(BaseModel):
    item: str
    quantity: int


class Order(BaseModel):
    status: Literal["paid", "due"]
    lines: list[Line]


TOOL: Any = {
    "type": "function",
    "function": {
        "name": "lookup_order",
        "description": "Looks up an order by its id.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "include_items": {"type": "boolean"}},
            "required": ["order_id", "include_items"],
            "additionalProperties": False,
        },
    },
}
QUESTION: Any = [{"role": "user", "content": "Use the tool to look up order A-1001 with items."}]
results: list[tuple[str, bool]] = []


def run(name: str, test: Callable[[], None]) -> None:
    try:
        test()
        results.append((name, True))
        print(f"PASS  {name}", flush=True)
    except Exception as error:
        results.append((name, False))
        # Our own error codes and assertions are safe to print; bodies are not.
        detail = error.code if isinstance(error, APIStatusError) else str(error).splitlines()[:1]
        print(f"FAIL  {name}: {type(error).__name__} {detail}", flush=True)


def team_key(base_url: str, admin_token: str, models: list[str]) -> str:
    """A team limited to one provider's models, so that "auto" must use that provider."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    with httpx.Client(base_url=base_url, headers=headers, trust_env=False) as admin:
        body = {"name": "sdk check", "config": {"allowed_models": models, "blocked_topics": []}}
        team = admin.post("/api/admin/teams", json=body).raise_for_status().json()
        issued = admin.post(f"/api/admin/teams/{team['id']}/keys").raise_for_status().json()
        return str(issued["api_key"])


def check_provider(client: OpenAI, provider: str, mode: str, default_model: str) -> None:
    ok: Any = [{"role": "user", "content": "Reply with OK"}]
    count: Any = [{"role": "user", "content": "Count from 1 to 30, separated by commas."}]

    def plain(model: str) -> Callable[[], None]:
        def test() -> None:
            raw = client.chat.completions.with_raw_response.create(model=model, messages=ok)
            assert raw.headers["x-tomato-provider"] == provider, "wrong provider"
            assert raw.headers["x-tomato-provider-mode"] == mode, "wrong mode"
            assert raw.headers["x-request-id"].startswith("req_"), "no request id"
            reply = raw.parse()
            assert reply.object == "chat.completion" and reply.id.startswith("chatcmpl-")
            assert reply.model == default_model, f"model is {reply.model}"
            assert reply.choices[0].message.content, "no content"
            assert reply.choices[0].finish_reason == "stop", reply.choices[0].finish_reason
            usage = reply.usage
            assert usage and usage.prompt_tokens > 0 and usage.completion_tokens > 0, "no usage"
            assert usage.total_tokens == usage.prompt_tokens + usage.completion_tokens

        return test

    def streaming() -> None:
        chunks = list(
            client.chat.completions.create(
                model="auto", messages=count, stream=True, stream_options={"include_usage": True}
            )
        )
        text = [c.choices[0].delta.content for c in chunks if c.choices]
        assert len([t for t in text if t]) > 1, "only one content chunk"
        finishes = [c.choices[0].finish_reason for c in chunks if c.choices]
        assert [f for f in finishes if f] == ["stop"], f"finish reasons {finishes[-3:]}"
        assert finishes[-1] == "stop", "content after the finish reason"
        assert len({c.id for c in chunks}) == 1, "chunk ids differ"
        assert chunks[-1].usage and not chunks[-1].choices, "usage is not the last chunk"
        assert all(c.usage is None for c in chunks[:-1]), "usage repeated"

    def streaming_without_usage() -> None:
        chunks = client.chat.completions.create(model="auto", messages=ok, stream=True)
        assert all(c.choices and c.usage is None for c in chunks), "unexpected usage chunk"

    def streamed_tool_call() -> None:
        stream = client.chat.completions.create(
            model="auto", messages=QUESTION, tools=[TOOL], tool_choice="required", stream=True
        )
        fragments, finish = [], None
        for chunk in stream:
            fragments += chunk.choices[0].delta.tool_calls or []
            finish = chunk.choices[0].finish_reason or finish
        assert finish == "tool_calls", f"finish reason is {finish}"
        first = [f for f in fragments if f.index == 0]
        assert first[0].id and first[0].function, "first fragment has no id"
        assert first[0].function.name == "lookup_order"
        text = "".join(f.function.arguments or "" for f in first if f.function)
        assert set(json.loads(text)) == {"order_id", "include_items"}, "wrong arguments"
        if mode == "fixture" and provider == "openai":
            assert len(first) > 3, "arguments were not fragmented"

    def tool_exchange(keep_extras: bool) -> Callable[[], None]:
        def test() -> None:
            first = client.chat.completions.create(
                model="auto", messages=QUESTION, tools=[TOOL], tool_choice="required"
            )
            assert first.choices[0].finish_reason == "tool_calls"
            message = first.choices[0].message
            assert message.tool_calls
            if keep_extras:
                history: Any = message
            else:  # a client that rebuilds messages from the documented fields only
                calls = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.function.name, "arguments": c.function.arguments},
                    }
                    for c in message.tool_calls
                    if c.type == "function"
                ]
                history = {"role": "assistant", "tool_calls": calls}
            answers: Any = [
                {"role": "tool", "tool_call_id": c.id, "content": '{"status":"delivered"}'}
                for c in message.tool_calls
            ]
            second = client.chat.completions.create(
                model="auto", messages=[*QUESTION, history, *answers], tools=[TOOL]
            )
            assert second.choices[0].message.content, "no answer after the tool result"

        return test

    def structured(stream: bool) -> Callable[[], None]:
        def test() -> None:
            ask: Any = [{"role": "user", "content": "Order A-1 is paid. It has 2 lines. Extract."}]
            if stream:
                with client.chat.completions.stream(
                    model="auto", messages=ask, response_format=Order
                ) as events:
                    parsed = events.get_final_completion().choices[0].message.parsed
            else:
                reply = client.chat.completions.parse(
                    model="auto", messages=ask, response_format=Order
                )
                parsed = reply.choices[0].message.parsed
            assert isinstance(parsed, Order), "nothing was parsed"

        return test

    def cancel() -> None:
        stream = client.chat.completions.create(model="auto", messages=count, stream=True)
        next(iter(stream))
        stream.close()
        client.chat.completions.create(model="auto", messages=ok)

    run(f"{provider}: plain chat with model auto", plain("auto"))
    run(f"{provider}: unknown model name", plain("some-model-nobody-has"))
    run(f"{provider}: stream in several chunks with usage", streaming)
    run(f"{provider}: stream without a usage chunk", streaming_without_usage)
    run(f"{provider}: streamed tool arguments", streamed_tool_call)
    run(f"{provider}: two-turn tool exchange", tool_exchange(keep_extras=True))
    run(f"{provider}: two-turn exchange, minimal client", tool_exchange(keep_extras=False))
    run(f"{provider}: structured output", structured(stream=False))
    run(f"{provider}: structured output, streamed", structured(stream=True))
    run(f"{provider}: early close, then a new request", cancel)


def check_errors(base_url: str, client: OpenAI) -> None:
    ok: Any = [{"role": "user", "content": "Reply with OK"}]

    def bad_key() -> None:
        try:
            stranger = OpenAI(base_url=f"{base_url}/v1", api_key="tmt_wrong", max_retries=0)
            stranger.chat.completions.create(model="auto", messages=ok)
        except AuthenticationError as error:
            assert error.code == "invalid_api_key", error.code
            return
        raise AssertionError("a wrong key was accepted")

    def unsupported() -> None:
        try:
            client.chat.completions.create(model="auto", messages=ok, logprobs=True)
        except BadRequestError as error:
            assert (error.code, error.param) == ("unsupported_value", "logprobs")
            return
        raise AssertionError("an unsupported option was accepted")

    run("wrong key raises AuthenticationError", bad_key)
    run("unsupported option raises BadRequestError", unsupported)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--live", action="store_true", help="send small paid requests")
    parser.add_argument("--provider", choices=["openai", "gemini"], action="append")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    admin_token = os.environ.get("TOMATO_ADMIN_TOKEN")
    if not admin_token:
        print("Set TOMATO_ADMIN_TOKEN first", file=sys.stderr)
        return 2
    mode = httpx.get(f"{base_url}/api/health", trust_env=False).json()["provider_mode"]
    expected = "real" if args.live else "fixture"
    if mode != expected:
        print(f"Refusing to run: the platform is in {mode} mode, not {expected}", file=sys.stderr)
        return 2
    client = None
    for provider in args.provider or ["openai", "gemini"]:
        models = [m.id for m in load_catalog().models if m.provider == provider]
        key = team_key(base_url, admin_token, models)
        client = OpenAI(base_url=f"{base_url}/v1", api_key=key, max_retries=0, timeout=120)
        check_provider(client, provider, mode, models[0])
    assert client is not None
    check_errors(base_url, client)
    failed = [name for name, passed in results if not passed]
    print(f"{len(results) - len(failed)} of {len(results)} SDK checks passed in {mode} mode")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
