"""Validates a Chat Completions request and reduces it to what the gateway supports.

Anything that would change the answer but is not supported is refused by name. Error messages
point at the field and never repeat its value.
"""

import json
from functools import cached_property
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from starlette.requests import Request

from apps.gateway.errors import GatewayError
from shared.catalog import ModelSpec
from shared.prompts import TomatoOptions

# Refused when set to anything but null, false or empty.
UNSUPPORTED = {
    "audio",
    "function_call",
    "functions",
    "logit_bias",
    "logprobs",
    "moderation",
    "prediction",
    "top_logprobs",
    "verbosity",
    "web_search_options",
}
# Accepted because clients send them routinely, but not forwarded: they do not affect the answer.
NOT_FORWARDED = {
    "metadata",
    "prompt_cache_key",
    "prompt_cache_retention",
    "safety_identifier",
    "service_tier",
    "store",
    "user",
}


class Lenient(BaseModel):
    """Messages echoed back by SDKs carry extra null fields, which are dropped."""

    model_config = ConfigDict(extra="ignore")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPart(Lenient):
    type: Literal["text"]
    text: str


Content = str | Annotated[list[TextPart], Field(min_length=1)]


class SystemMessage(Lenient):
    role: Literal["system"]
    content: Content
    name: str | None = None


class DeveloperMessage(Lenient):
    role: Literal["developer"]
    content: Content
    name: str | None = None


class UserMessage(Lenient):
    role: Literal["user"]
    content: Content
    name: str | None = None


class CalledFunction(Lenient):
    name: str
    arguments: str


class GoogleExtra(Lenient):
    thought_signature: str


class ExtraContent(Lenient):
    google: GoogleExtra


class ToolCall(Lenient):
    id: str = Field(min_length=1)
    type: Literal["function"] = "function"
    function: CalledFunction
    extra_content: ExtraContent | None = None


class AssistantMessage(Lenient):
    role: Literal["assistant"]
    content: Content | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None

    @model_validator(mode="after")
    def _says_something(self) -> Self:
        if self.content is None and not self.tool_calls:
            raise ValueError("needs content or tool_calls")
        return self


class ToolMessage(Lenient):
    role: Literal["tool"]
    content: Content
    tool_call_id: str


Message = Annotated[
    SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolMessage,
    Field(discriminator="role"),
]
FunctionName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class FunctionDefinition(Strict):
    name: FunctionName
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(Strict):
    type: Literal["function"]
    function: FunctionDefinition


class NamedFunction(Strict):
    name: FunctionName


class NamedToolChoice(Strict):
    type: Literal["function"]
    function: NamedFunction


class JsonSchema(Strict):
    name: FunctionName
    description: str | None = None
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    strict: bool | None = None


class ResponseFormat(Strict):
    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchema | None = None

    @model_validator(mode="after")
    def _schema_is_present(self) -> Self:
        if (self.type == "json_schema") != (self.json_schema is not None):
            raise ValueError("json_schema is needed for type json_schema, and only then")
        return self


class StreamOptions(Lenient):
    include_usage: bool = False


class ChatRequest(Strict):
    model: str = Field(default="auto", min_length=1, max_length=200)
    # Ours, not OpenAI's. Declared before messages, whose check needs it.
    tomato: TomatoOptions | None = None
    messages: list[Message]
    stream: bool = False
    stream_options: StreamOptions | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    stop: str | Annotated[list[str], Field(max_length=4)] | None = None
    seed: int | None = None
    reasoning_effort: str | None = Field(default=None, pattern="^[a-z]{1,16}$")
    tools: list[Tool] | None = Field(default=None, max_length=128)
    tool_choice: Literal["none", "auto", "required"] | NamedToolChoice | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None
    n: Literal[1] | None = None
    modalities: list[Literal["text"]] | None = None

    @field_validator("messages")
    @classmethod
    def _there_is_something_to_answer(
        cls, messages: list[Message], info: ValidationInfo
    ) -> list[Message]:
        options = info.data.get("tomato")
        if not messages and not (options and options.prompt):
            raise ValueError("needs at least one message")
        return messages

    @model_validator(mode="after")
    def _tools_are_consistent(self) -> Self:
        names = [tool.function.name for tool in self.tools or []]
        if len(names) != len(set(names)):
            raise ValueError("tools contains the same function name twice")
        if self.tool_choice not in (None, "none", "auto") and not names:
            raise ValueError("tool_choice needs tools")
        if isinstance(self.tool_choice, NamedToolChoice) and (
            self.tool_choice.function.name not in names
        ):
            raise ValueError("tool_choice names a function that is not in tools")
        called: set[str] = set()
        for message in self.messages:
            if isinstance(message, AssistantMessage):
                called |= {call.id for call in message.tool_calls or []}
            elif isinstance(message, ToolMessage) and message.tool_call_id not in called:
                raise ValueError("a tool message answers a tool_call_id that was never called")
        return self

    @property
    def include_usage(self) -> bool:
        return bool(self.stream_options and self.stream_options.include_usage)

    @property
    def uses_tools(self) -> bool:
        """History counts: a model that cannot call tools cannot read earlier calls either."""
        called = any(isinstance(m, AssistantMessage) and m.tool_calls for m in self.messages)
        return bool(self.tools) or called

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @cached_property
    def estimated_input_tokens(self) -> int:
        """Rough, for choosing a model and never for billing: about four letters per token in
        English, and one or two characters in most other scripts."""
        ascii_count = len(self._text.encode("ascii", "ignore"))
        return ascii_count // 4 + (self.text_size - ascii_count) * 2 // 3 + 1

    @property
    def most_input_tokens(self) -> int:
        """An upper bound, for reserving money: a token is never shorter than one byte, and the
        JSON around each message outweighs the few tokens a provider adds to it."""
        return len(self._text.encode())

    @property
    def text_size(self) -> int:
        return len(self._text)

    @cached_property
    def _text(self) -> str:
        fields = {"messages", "tools", "response_format"}
        body = self.model_dump(mode="json", include=fields, exclude_none=True)
        return json.dumps(body, ensure_ascii=False)

    def output_allowance(self, model: ModelSpec) -> int:
        return min(self.output_limit or model.max_output_tokens, model.max_output_tokens)

    def changed(self, **update: Any) -> Self:
        """A copy with other values. model_copy alone would keep sizes cached for the old text."""
        copy = self.model_copy(update=update)
        for name in ("_text", "estimated_input_tokens"):
            copy.__dict__.pop(name, None)
        return copy

    def payload_for(self, model: ModelSpec) -> tuple[dict[str, Any], list[str]]:
        """The provider body, plus the names of optional hints this model does not accept."""
        payload = self.model_dump(
            mode="json",
            by_alias=True,
            exclude_none=True,
            exclude={
                "model",
                "stream",
                "stream_options",
                "n",
                "modalities",
                "max_tokens",
                "tomato",
            },
        )
        if not self.tools:
            for name in ("tools", "tool_choice", "parallel_tool_calls"):
                payload.pop(name, None)
        if self.output_limit:
            payload["max_completion_tokens"] = self.output_allowance(model)
        dropped = sorted(model.unsupported_params & payload.keys())
        for name in dropped:
            del payload[name]
        return payload, dropped


_MESSAGES: TypeAdapter[list[Message]] = TypeAdapter(list[Message])


def parse_messages(messages: list[dict[str, str]]) -> list[Message]:
    return _MESSAGES.validate_python(messages)


def _refuse(message: str, param: str | None, code: str = "invalid_value") -> GatewayError:
    return GatewayError(400, code, message, param=param)


def _describe(error: ValidationError) -> GatewayError:
    first = error.errors(include_url=False, include_input=False, include_context=False)[0]
    # Drop the tags pydantic adds for each union member, keeping real field names and positions.
    roles = {"system", "developer", "user", "assistant", "tool"}
    path = [str(p) for p in first["loc"] if p not in roles and str(p)[:1].isalnum()]
    param = ".".join(p for p in path if p not in {"str", "NamedToolChoice"} and "[" not in p)
    message = first["msg"].removeprefix("Value error, ")
    return _refuse(f"{param}: {message}" if param else message, param or None)


def parse_chat_request(raw: bytes) -> ChatRequest:
    try:
        body = json.loads(raw)
    except ValueError:
        raise _refuse("The request body is not valid JSON.", None, "invalid_json") from None
    if not isinstance(body, dict):
        raise _refuse("The request body must be a JSON object.", None)
    body = {k: v for k, v in body.items() if v is not None and k not in NOT_FORWARDED}
    for name in sorted(UNSUPPORTED & body.keys()):
        if body.pop(name):
            raise _refuse(f"{name} is not supported by this gateway.", name, "unsupported_value")
    try:
        return ChatRequest.model_validate(body)
    except ValidationError as error:
        raise _describe(error) from None


async def read_chat_request(request: Request, max_bytes: int) -> ChatRequest:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > max_bytes:
            raise GatewayError(413, "request_too_large", "The request body is too large.")
    return parse_chat_request(bytes(raw))
