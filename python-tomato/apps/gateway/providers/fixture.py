"""Offline stand-in for both providers. Used only when TOMATO_PROVIDER_MODE=fixture.

It replaces the network, not the adapters: requests and replies still pass through the real
OpenAI and Gemini adapters, in each provider's own dialect. Text replies say they are a
fixture, except a bare label for an eval. Every response carries X-Tomato-Provider-Mode: fixture.
"""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import re2

from shared.providers import ProviderName


class FixtureStream(httpx.AsyncByteStream):
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for event in self._events:
            yield f"data: {json.dumps(event)}\n\n".encode()
        yield b"data: [DONE]\n\n"


class FixtureTransport(httpx.AsyncBaseTransport):
    def __init__(self, provider: ProviderName) -> None:
        self._provider = provider

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        if self._provider is ProviderName.GEMINI and _missing_signature(body["messages"]):
            error = {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "signature"}}
            return httpx.Response(400, json=[error])
        message, finish = self._reply(body)
        usage = self._usage(body, message)
        if not body["stream"]:
            choice = {"index": 0, "message": message, "finish_reason": finish}
            return httpx.Response(200, json={"choices": [choice], "usage": usage})
        events = [_event(delta) for delta in self._deltas(message)]
        events.append(_event({}, finish))
        events.append({"choices": [], "usage": usage})
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=FixtureStream(events))

    def _reply(self, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        choice = body.get("tool_choice", "auto")
        answered = body["messages"][-1]["role"] == "tool"
        if body.get("tools") and (found := _next_call(body, choice)):
            name, arguments = found[0], json.dumps(found[1])
            call: dict[str, Any] = {
                "id": "call_fixture_1",
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
            if self._provider is ProviderName.GEMINI:
                # As Gemini may do: no usable id, a signature, and "stop" as the finish reason.
                call["id"] = ""
                call["extra_content"] = {"google": {"thought_signature": "fixture-signature"}}
                return {"role": "assistant", "content": None, "tool_calls": [call]}, "stop"
            return {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"

        response_format = body.get("response_format") or {}
        if response_format.get("type") == "json_schema":
            text = json.dumps(example(response_format["json_schema"].get("schema") or {}))
        elif response_format.get("type") == "json_object":
            text = json.dumps({"fixture": self._provider.value})
        elif not answered and (labels := _labels(body["messages"])):
            text = _arbitrary_label(self._provider, body["messages"], labels)
        else:
            source = "a reply after your tool result" if answered else "a canned reply"
            text = f"[fixture:{self._provider.value}] This is {source}, not a real model."
        return {"role": "assistant", "content": text}, "stop"

    def _deltas(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        if calls := message.get("tool_calls"):
            if self._provider is ProviderName.GEMINI:
                return [{"role": "assistant", "tool_calls": [calls[0] | {"index": 0}]}]
            function = calls[0]["function"]
            start = calls[0] | {"index": 0, "function": function | {"arguments": ""}}
            text = function["arguments"]
            pieces = [text[i : i + 5] for i in range(0, len(text), 5)]
            fragments = [{"index": 0, "function": {"arguments": piece}} for piece in pieces]
            return [{"tool_calls": [item]} for item in [start, *fragments]]
        words = message["content"].split(" ")
        spaced = [word if i == 0 else f" {word}" for i, word in enumerate(words)]
        return [{"role": "assistant", "content": ""}, *({"content": word} for word in spaced)]

    def _usage(self, body: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """Made-up but repeatable counts: one token per four characters."""
        prompt = len(json.dumps(body["messages"])) // 4
        completion = max(1, len(json.dumps(message)) // 4)
        thinking = 7 if self._provider is ProviderName.GEMINI else 0  # seen only in the total
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion + thinking,
        }


def _event(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _labels(messages: list[dict[str, Any]]) -> list[str]:
    """The labels, if the instructions say "Answer with exactly one of: a, b, c"."""
    instructions = json.dumps(messages[0]["content"])
    found = re.search(r"Answer with exactly one of: ([a-z_, ]+)", instructions)
    return [label.strip() for label in found[1].split(",")] if found else []


def _arbitrary_label(
    provider: ProviderName, messages: list[dict[str, Any]], labels: list[str]
) -> str:
    """Always the same for the same request, and otherwise meaningless: nothing is understood."""
    digest = hashlib.sha256(json.dumps([provider.value, messages]).encode()).digest()
    return labels[digest[0] % len(labels)]


def _next_call(body: dict[str, Any], choice: Any) -> tuple[str, dict[str, Any]] | None:
    """Goes through the tools in their order, once each per question. A tool is left out if an
    argument with a pattern or a list of options does not appear in what the user wrote. This is
    text matching, not understanding."""
    functions = [tool["function"] for tool in body["tools"]]
    messages = body["messages"]
    if choice == "none":
        return None
    if choice != "auto":
        if messages[-1]["role"] == "tool":
            return None
        wanted = choice["function"]["name"] if isinstance(choice, dict) else None
        forced = next((f for f in functions if f["name"] == wanted), functions[0])
        return forced["name"], example(forced.get("parameters") or {"type": "object"})
    asked = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    called = {
        call["function"]["name"]
        for message in messages[asked:]
        for call in message.get("tool_calls") or []
    }
    said = json.dumps([m["content"] for m in messages if m["role"] == "user"], ensure_ascii=False)
    for function in functions:
        if function["name"] not in called:
            arguments = _arguments(function.get("parameters") or {"type": "object"}, said)
            if arguments is not None:
                return function["name"], arguments
    return None


def _arguments(schema: dict[str, Any], said: str) -> dict[str, Any] | None:
    whole = example(schema)
    if not isinstance(whole, dict):
        return None
    for name, rule in schema.get("properties", {}).items():
        if not (rule.get("pattern") or rule.get("enum")):
            continue
        found = None
        if rule.get("enum"):
            words = {str(option): str(option).replace("_", " ") for option in rule["enum"]}
            found = next((o for o, word in words.items() if word in said.casefold()), None)
        else:
            try:
                match = re2.search(rule["pattern"].strip("^$"), said)
            except re2.error:
                match = None
            found = match and match[0]
        if found is not None:
            whole[name] = found
        elif name in schema.get("required", []):
            return None
        else:
            del whole[name]
    return whole


def _missing_signature(messages: list[dict[str, Any]]) -> bool:
    histories = [message["tool_calls"][0] for message in messages if message.get("tool_calls")]
    return any(not call.get("extra_content") for call in histories)


def example(schema: dict[str, Any], depth: int = 0, root: dict[str, Any] | None = None) -> Any:
    """A small value that fits common JSON Schemas."""
    root = root if root is not None else schema
    if isinstance(ref := schema.get("$ref"), str) and depth < 5:
        target: Any = root
        for part in ref.removeprefix("#").strip("/").split("/"):
            target = target.get(part, {}) if part else target
        return example(target, depth + 1, root)
    if options := schema.get("anyOf") or schema.get("oneOf"):
        return example(options[0], depth + 1, root)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0]
    if kind == "object" or "properties" in schema:
        properties = schema.get("properties", {}) if depth < 5 else {}
        return {name: example(value, depth + 1, root) for name, value in properties.items()}
    if kind == "array":
        return (
            [example(schema["items"], depth + 1, root)] if schema.get("items") and depth < 5 else []
        )
    values = {
        "integer": schema.get("minimum", 1),
        "number": schema.get("minimum", 1.5),
        "boolean": True,
        "null": None,
    }
    return values.get(kind or "", "example")
