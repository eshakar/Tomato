"""Checks every request before anything else sees it: no cache, provider, log or trace.

Only `guard` creates a SafeChatRequest, and the dispatcher accepts nothing else, so the type
checker refuses code that would send an unsanitised request to a provider.
"""

import asyncio
import logging
from typing import Any

from apps.gateway.chat_request import (
    ChatRequest,
    Content,
    DeveloperMessage,
    SystemMessage,
    UserMessage,
)
from apps.gateway.errors import GatewayError
from apps.gateway.topics import blocked_topic
from shared.redaction import Redactor, redact_text, walk_strings

log = logging.getLogger(__name__)
LARGE_REQUEST_CHARS = 100_000

# In a JSON Schema these hold data, so even numbers in them can be personal.
_SCHEMA_DATA = {"default", "examples", "enum", "const"}
_SCHEMA_NAMES = {"properties", "$defs", "definitions", "dependentRequired", "dependentSchemas"}
_SCHEMA_REFERENCES = {"required", "type", "$ref"}


class SafeChatRequest(ChatRequest):
    """A request whose text has been redacted."""


def _identifier(redactor: Redactor, name: str, param: str) -> None:
    """Names must reach the provider unchanged, so one holding personal data is refused."""
    if redactor.plain(name) != name:
        raise GatewayError(
            400,
            "sensitive_identifier",
            "A function or schema property name looks like personal data. Rename it.",
            param=param,
        )


def _schema(redactor: Redactor, value: Any, param: str, key: str = "") -> Any:
    if key in _SCHEMA_DATA:
        return _data(redactor, value, key)
    if key in _SCHEMA_NAMES and isinstance(value, dict):
        for name in value:
            _identifier(redactor, name, param)
        return {name: _schema(redactor, item, param) for name, item in value.items()}
    if key in _SCHEMA_REFERENCES or (not key and isinstance(value, list)):
        walk_strings(value, lambda text, _: _identifier(redactor, text, param))
        return value
    if isinstance(value, dict):
        for name in value:
            _identifier(redactor, str(name), param)
        return {name: _schema(redactor, item, param, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_schema(redactor, item, param, key) for item in value]
    return redactor.text(value, key) if isinstance(value, str) else value


def _data(redactor: Redactor, value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return {redactor.plain(k): _data(redactor, v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_data(redactor, item, key) for item in value]
    if isinstance(value, str):
        return redactor.text(value, key)
    if isinstance(value, int) and not isinstance(value, bool):
        clean = redactor.plain(str(value), key)
        return value if clean == str(value) else clean
    return value


def sanitise(chat: ChatRequest, redactor: Redactor) -> SafeChatRequest:
    body = chat.model_dump(mode="json", by_alias=True, exclude_none=True)
    call_ids: dict[str, str] = {}

    def call_id(original: str) -> str:
        # Opaque to the provider, which only needs a call and its answer to match.
        if redact_text(original) == original:
            return original
        return call_ids.setdefault(original, f"call_redacted_{len(call_ids) + 1}")

    for message in body["messages"]:
        if isinstance(content := message.get("content"), str):
            message["content"] = redactor.text(content)
        for part in content if isinstance(content, list) else []:
            part["text"] = redactor.text(part["text"])
        if name := message.get("name"):
            message["name"] = redactor.plain(name)
        for call in message.get("tool_calls") or []:
            call["id"] = call_id(call["id"])
            _identifier(redactor, call["function"]["name"], "messages")
            call["function"]["arguments"] = redactor.text(call["function"]["arguments"])
        if original := message.get("tool_call_id"):
            message["tool_call_id"] = call_id(original)
    for tool in body.get("tools") or []:
        function = tool["function"]
        _identifier(redactor, function["name"], "tools")
        if "description" in function:
            function["description"] = redactor.text(function["description"])
        if "parameters" in function:
            function["parameters"] = _schema(redactor, function["parameters"], "tools")
    if described := (body.get("response_format") or {}).get("json_schema"):
        _identifier(redactor, described["name"], "response_format")
        if "description" in described:
            described["description"] = redactor.text(described["description"])
        if "schema" in described:
            described["schema"] = _schema(redactor, described["schema"], "response_format")
    if "stop" in body:
        body["stop"] = walk_strings(body["stop"], lambda text, _: redactor.plain(text))
    return SafeChatRequest.model_validate(body)


def _texts(content: Content | None) -> list[str]:
    if content is None:
        return []
    return [content] if isinstance(content, str) else [" ".join(part.text for part in content)]


def _guard(chat: ChatRequest, topics: list[str]) -> tuple[SafeChatRequest, Redactor]:
    redactor = Redactor()
    safe = sanitise(chat, redactor)
    user = [t for m in safe.messages if isinstance(m, UserMessage) for t in _texts(m.content)]
    instructions = [
        text
        for message in safe.messages
        if isinstance(message, SystemMessage | DeveloperMessage)
        for text in _texts(message.content)
    ]
    if blocked_topic(user, instructions, topics):
        log.info("blocked_topic")
        raise GatewayError(
            400,
            "blocked_topic",
            "This request is about a topic that this team does not allow.",
            type_="policy_violation",
            param="messages",
        )
    return safe, redactor


async def guard(chat: ChatRequest, topics: list[str]) -> tuple[SafeChatRequest, Redactor]:
    if chat.text_size > LARGE_REQUEST_CHARS:  # keep other requests moving meanwhile
        return await asyncio.to_thread(_guard, chat, topics)
    return _guard(chat, topics)
