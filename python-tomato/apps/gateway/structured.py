"""Makes sure a json_schema reply really matches its schema, with one chance to repair it.

Schemas and replies are both untrusted, so everything is bounded: size, depth, total validation
steps, and regular expressions, which run on RE2 because it cannot be made to take forever.
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

import re2
from jsonschema import Draft202012Validator, ValidationError, validators
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from apps.gateway.chat_request import AssistantMessage, UserMessage
from apps.gateway.dispatch import Answer, Dispatcher
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.providers.types import Completion, Usage
from apps.gateway.routing import Route
from shared.redaction import Redactor

MAX_SCHEMA_BYTES = 64 * 1024
MAX_SCHEMA_DEPTH = 32
MAX_REPLY_CHARS = 2_000_000
MAX_STEPS = 200_000
MAX_PROBLEMS = 5
_DIALECTS = {
    "https://json-schema.org/draft/2020-12/schema",
    "http://json-schema.org/draft-07/schema",
}
# Each can point outside the schema or change how references resolve, except patternProperties,
# whose expressions the library would run with Python's unbounded engine.
_REFUSED = {"$id", "$anchor", "$dynamicRef", "$dynamicAnchor", "$recursiveRef", "$vocabulary"} | {
    "patternProperties"
}
_DATA = {"default", "examples", "enum", "const"}
_NAMED = {"properties", "$defs", "definitions", "dependentSchemas"}

_steps: ContextVar[list[int]] = ContextVar("steps")


class _TooComplexError(Exception):
    pass


def _counted(keyword: Callable[..., Any]) -> Callable[..., Iterator[ValidationError]]:
    def check(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[ValidationError]:
        left = _steps.get()
        left[0] -= 1
        if left[0] < 0:
            raise _TooComplexError
        yield from keyword(validator, value, instance, schema) or ()

    return check


def _pattern(_: Any, value: str, instance: Any, schema: Any) -> Iterator[ValidationError]:
    if isinstance(instance, str) and not re2.search(value, instance):
        yield ValidationError("does not match the pattern")


_Validator = validators.extend(
    Draft202012Validator,
    {
        name: _counted(_pattern if name == "pattern" else function)
        for name, function in Draft202012Validator.VALIDATORS.items()
    },
)


def _invalid_schema(reason: str) -> GatewayError:
    return GatewayError(
        400, "invalid_json_schema", f"response_format: {reason}", param="response_format"
    )


def _inspect(schema: Any, depth: int = 0) -> None:
    if depth > MAX_SCHEMA_DEPTH:
        raise _invalid_schema(f"the schema is nested more than {MAX_SCHEMA_DEPTH} levels deep.")
    if isinstance(schema, list):
        for item in schema:
            _inspect(item, depth + 1)
    if not isinstance(schema, dict):
        return
    for key, value in schema.items():
        if key in _REFUSED:
            raise _invalid_schema(f"{key} is not supported.")
        if key == "$schema" and str(value).rstrip("#") not in _DIALECTS:
            raise _invalid_schema("$schema must be draft 2020-12 or draft 7.")
        if key == "$ref" and not (isinstance(value, str) and value.startswith("#")):
            raise _invalid_schema("$ref may only point inside the same schema.")
        if key == "pattern" and isinstance(value, str):
            try:
                re2.compile(value)
            except re2.error:
                raise _invalid_schema("a pattern is invalid or uses unsupported syntax.") from None
        if key in _NAMED and isinstance(value, dict):
            for item in value.values():
                _inspect(item, depth + 1)
        elif key not in _DATA:
            _inspect(value, depth + 1)


def _refuse_constant(name: str) -> None:
    raise ValueError(name)


class OutputContract:
    """A checked schema. Raises GatewayError if the schema itself cannot be used."""

    def __init__(self, schema: dict[str, Any] | None) -> None:
        schema = schema if schema is not None else {}
        if len(json.dumps(schema, ensure_ascii=False).encode()) > MAX_SCHEMA_BYTES:
            raise _invalid_schema(f"the schema is larger than {MAX_SCHEMA_BYTES // 1024} KB.")
        _inspect(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            place = "/".join(str(part) for part in error.absolute_path) or "the top level"
            raise _invalid_schema(f"the schema is not valid at {place}.") from None
        # An empty registry has no way to fetch anything, whatever the schema says.
        self._validator = _Validator(schema, registry=Registry())

    def problems(self, text: str) -> list[str]:
        """What is wrong with a reply: places and rules, never values. Empty if it is valid."""
        if len(text) > MAX_REPLY_CHARS:
            return ["The reply is too long."]
        try:
            value = json.loads(text, parse_constant=_refuse_constant)
        except (ValueError, RecursionError):
            return ["The reply is not valid JSON."]
        _steps.set([MAX_STEPS])
        found = []
        try:
            for error in self._validator.iter_errors(value):
                found.append(f"{error.json_path}: breaks the rule '{error.validator}'")
                if len(found) == MAX_PROBLEMS:
                    break
        except (_TooComplexError, RecursionError):
            raise _invalid_schema("the schema is too complex to check.") from None
        except Unresolvable:
            raise _invalid_schema("a $ref points to something that does not exist.") from None
        return found


def _add(first: Usage | None, second: Usage | None) -> Usage | None:
    """Both generations are paid for. If either count is missing, the total is unknown."""
    if first is None or second is None:
        return None
    return Usage(
        prompt_tokens=first.prompt_tokens + second.prompt_tokens,
        completion_tokens=first.completion_tokens + second.completion_tokens,
        cached_tokens=first.cached_tokens + second.cached_tokens,
        cache_write_tokens=first.cache_write_tokens + second.cache_write_tokens,
        reasoning_tokens=first.reasoning_tokens + second.reasoning_tokens,
    )


def _repair_request(
    chat: SafeChatRequest, completion: Completion, problems: list[str], redactor: Redactor
) -> SafeChatRequest:
    previous = redactor.text((completion.content or "")[:MAX_REPLY_CHARS]) or "(empty)"
    advice = redactor.plain("\n".join(f"- {problem}" for problem in problems))
    request = (
        "Your last reply does not match the required JSON schema.\n"
        f"{advice}\nReply again with only the corrected JSON."
    )
    messages = [
        *chat.messages,
        AssistantMessage(role="assistant", content=previous),
        UserMessage(role="user", content=request),
    ]
    return chat.changed(messages=messages, tool_choice="none" if chat.tools else None)


async def run_structured(
    dispatcher: Dispatcher,
    route: Route,
    chat: SafeChatRequest,
    contract: OutputContract,
    redactor: Redactor,
    deadline: float,
) -> Answer:
    """A complete, checked reply. Nothing reaches the client before the check, even for streams."""

    async def generate(request: SafeChatRequest) -> tuple[Answer, Completion, list[str]]:
        answer = await dispatcher.run(route, request, deadline)
        completion = answer.completion
        if completion is None:
            raise RuntimeError("a structured reply is never streamed from the provider")
        if completion.finish_reason == "content_filter":
            # Whatever was written before the provider stopped cannot be trusted to be valid.
            return answer, replace(completion, content=None), []
        if completion.tool_calls or completion.refusal:
            return answer, completion, []  # not a reply in the schema, and not meant to be
        problems = await asyncio.to_thread(contract.problems, completion.content or "")
        if problems:
            route.attempts[-1].outcome = "invalid_output"
        return answer, completion, problems

    whole = chat.changed(stream=False, stream_options=None)
    answer, completion, problems = await generate(whole)
    if not problems:
        return replace(answer, completion=completion)

    # Ask the same model first. Exactly one more reply is ever checked.
    route.ranked.sort(key=lambda model: model.id != answer.model.id)
    repair = _repair_request(whole, completion, problems, redactor)
    second, repaired, problems = await generate(repair)
    if problems:
        raise GatewayError(
            502,
            "invalid_structured_output",
            "The model's reply did not match the JSON schema, even after one repair.",
            type_="server_error",
            # The OpenAI SDK would otherwise repeat, and pay for, the whole exchange.
            headers={"x-should-retry": "false"},
        )
    return replace(
        second, completion=replace(repaired, usage=_add(completion.usage, repaired.usage))
    )
