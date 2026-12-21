"""What every provider adapter accepts and returns, whatever its upstream dialect."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from shared.catalog import ModelSpec
from shared.providers import ProviderName


class FailureKind(StrEnum):
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    INVALID_RESPONSE = "invalid_response"
    REJECTED = "rejected"
    CREDENTIALS = "credentials"
    MODEL_NOT_FOUND = "model_not_found"


class ProviderError(Exception):
    """Carries only safe facts. Upstream error text can quote the prompt, so it stays out."""

    def __init__(
        self,
        provider: ProviderName,
        kind: FailureKind,
        *,
        status: int | None = None,
        upstream_code: str | None = None,
        retry_after: float | None = None,
        unsent: bool = False,
    ) -> None:
        super().__init__(f"{provider.value}: {kind.value}")
        self.provider = provider
        self.kind = kind
        self.status = status
        self.upstream_code = upstream_code
        self.retry_after = retry_after
        self.unsent = unsent

    @property
    def may_be_billed(self) -> bool:
        """An error status means no generation was billed. Google documents that, and we assume
        the same for OpenAI. A lost connection or a timeout says nothing either way."""
        return not self.unsent and self.status in (None, 200)


@dataclass(frozen=True)
class ProviderCall:
    model: ModelSpec
    # A validated Chat Completions body, without model, stream or any unsupported field.
    payload: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int  # includes reasoning, because providers bill it as output
    cached_tokens: int = 0  # part of prompt_tokens, as is the next one
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class ToolCallDelta:
    """`index` is stable per call. id and name arrive once, with the first fragment."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str = ""
    # Gemini only: opaque, and must come back with the call on the next turn.
    signature: str | None = None


@dataclass(frozen=True)
class Delta:
    content: str | None = None
    refusal: str | None = None
    tool_calls: tuple[ToolCallDelta, ...] = ()
    finish_reason: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class Completion:
    content: str | None
    refusal: str | None
    finish_reason: str
    usage: Usage | None
    tool_calls: list[ToolCallDelta] = field(default_factory=list)


class Provider(Protocol):
    name: ProviderName

    async def complete(self, call: ProviderCall) -> Completion: ...

    def stream(self, call: ProviderCall) -> AsyncGenerator[Delta]:
        """Content first, then exactly one finish_reason, then usage if the provider sent it.

        Raises ProviderError if the upstream fails or ends early. Closing the generator closes
        the upstream connection.
        """
        ...

    async def close(self) -> None: ...
