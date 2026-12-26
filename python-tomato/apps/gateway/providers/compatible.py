"""Shared adapter for providers that speak the Chat Completions format over HTTP.

Subclasses change the outgoing body. Everything read back is normalised here, because even
"compatible" providers differ in tool ids, tool indexes, finish reasons and usage totals.
"""

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any

import httpx

from apps.gateway.providers.types import (
    Completion,
    Delta,
    FailureKind,
    ProviderCall,
    ProviderError,
    ToolCallDelta,
    Usage,
)
from shared.providers import ProviderName

ERROR_BODY_LIMIT = 64 * 1024
FINISH_REASONS = {
    "stop": "stop",
    "length": "length",
    "max_tokens": "length",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
    "content_filter": "content_filter",
    "safety": "content_filter",
    "recitation": "content_filter",
    "blocklist": "content_filter",
    "prohibited_content": "content_filter",
}


# What follows [DONE] is normally just the end of the body, already in the same packet.
REST_SECONDS = 1.0


async def _read_rest(events: AsyncIterator[str]) -> None:
    """Reads past [DONE] to the end of the body, ignoring it. httpx closes a connection whose
    response was not read to the end, so without this every call would open a new connection
    and, against a real provider, a new TLS session."""
    with contextlib.suppress(TimeoutError, httpx.HTTPError):
        async with asyncio.timeout(REST_SECONDS):
            async for _ in events:
                pass


async def sse_data(chunks: AsyncIterator[bytes]) -> AsyncGenerator[str]:
    """Yields the data of each server-sent event.

    Splits bytes on newlines only. Text line-splitting would also break on characters such as
    U+2028, which are legal inside the JSON.
    """
    buffer = b""
    data: list[bytes] = []
    async for chunk in chunks:
        buffer += chunk
        *lines, buffer = buffer.split(b"\n")
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                yield b"\n".join(data).decode()
                data = []
    if buffer.startswith(b"data:"):
        data.append(buffer[5:].strip())
    if data:
        yield b"\n".join(data).decode()


class ToolCallTracker:
    """Gives each tool call one id and one index, however the provider numbers them.

    Gemini can omit ids, and can send several complete calls that all claim index 0.
    """

    def __init__(self) -> None:
        self._open: dict[int, int] = {}  # upstream index -> our index
        self._ids: dict[int, str | None] = {}  # our index -> upstream id

    @property
    def any(self) -> bool:
        return bool(self._ids)

    def normalise(self, raw: dict[str, Any], position: int) -> ToolCallDelta:
        function = raw.get("function") or {}
        upstream_id = raw.get("id") or None
        name = function.get("name") or None
        key = raw["index"] if isinstance(raw.get("index"), int) else position
        current = self._open.get(key)
        is_new = current is None or (
            upstream_id != self._ids[current] if upstream_id else name is not None
        )
        if current is None or is_new:
            current = len(self._ids)
            self._open[key] = current
            self._ids[current] = upstream_id
        google = (raw.get("extra_content") or {}).get("google") or {}
        return ToolCallDelta(
            index=current,
            id=(upstream_id or f"call_{uuid.uuid4().hex[:24]}") if is_new else None,
            name=name if is_new else None,
            arguments=function.get("arguments") or "",
            signature=google.get("thought_signature"),
        )


def parse_usage(raw: dict[str, Any] | None) -> Usage | None:
    if not raw or not isinstance(raw.get("prompt_tokens"), int):
        return None
    prompt = raw["prompt_tokens"]
    completion = raw.get("completion_tokens") or 0
    reasoning = (raw.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
    # Some replies count thinking only in the total. It is billed as output, so include it.
    hidden = (raw.get("total_tokens") or 0) - prompt - completion
    if hidden > 0:
        completion += hidden
        reasoning = max(reasoning, hidden)
    details = raw.get("prompt_tokens_details") or {}
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=details.get("cached_tokens") or 0,
        cache_write_tokens=details.get("cache_write_tokens") or 0,
        reasoning_tokens=reasoning,
    )


def parse_finish(raw: Any, has_tool_calls: bool) -> str | None:
    if not isinstance(raw, str):
        return None
    reason = FINISH_REASONS.get(raw.lower(), "stop")
    # Gemini may say "stop" after a tool call; clients decide what to do next from this value.
    return "tool_calls" if has_tool_calls and reason == "stop" else reason


class CompatibleProvider:
    name: ProviderName
    # Error codes that blame the model's own output, not the request. Another try may work.
    model_faults: frozenset[str] = frozenset()

    def __init__(self, client: httpx.AsyncClient, response_timeout: float = 150) -> None:
        self._client = client
        self._response_timeout = httpx.Timeout(response_timeout, connect=5)

    async def close(self) -> None:
        await self._client.aclose()

    def prepare(self, call: ProviderCall) -> dict[str, Any]:
        raise NotImplementedError

    async def complete(self, call: ProviderCall) -> Completion:
        body = self.prepare(call) | {"stream": False}
        try:
            response = await self._client.post(
                "chat/completions", json=body, timeout=self._response_timeout
            )
        except httpx.HTTPError as error:
            raise self._transport_error(error) from None
        if response.status_code != 200:
            raise self._status_error(response, response.content)
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            tracker = ToolCallTracker()
            calls = [
                tracker.normalise(raw | {"index": position}, position)
                for position, raw in enumerate(message.get("tool_calls") or [])
            ]
            return Completion(
                content=message.get("content"),
                refusal=message.get("refusal"),
                tool_calls=calls,
                finish_reason=parse_finish(choice.get("finish_reason"), tracker.any) or "stop",
                usage=parse_usage(data.get("usage")),
            )
        except (ValueError, LookupError, TypeError, AttributeError):
            raise ProviderError(self.name, FailureKind.INVALID_RESPONSE, status=200) from None

    async def stream(self, call: ProviderCall) -> AsyncGenerator[Delta]:
        # Usage is always requested, for accounting, even if the client did not ask for it.
        body = self.prepare(call) | {"stream": True, "stream_options": {"include_usage": True}}
        try:
            async with self._client.stream("POST", "chat/completions", json=body) as response:
                if response.status_code != 200:
                    raise self._status_error(response, await _read_limited(response))
                async with aclosing(self._deltas(response)) as deltas:
                    async for delta in deltas:
                        yield delta
        except httpx.HTTPError as error:
            raise self._transport_error(error) from None

    async def _deltas(self, response: httpx.Response) -> AsyncGenerator[Delta]:
        tracker = ToolCallTracker()
        finish: str | None = None
        usage: Usage | None = None
        async with aclosing(sse_data(response.aiter_bytes())) as events:
            async for data in events:
                if data == "[DONE]":
                    await _read_rest(events)
                    break
                try:
                    event = json.loads(data)
                    if event.get("error"):
                        raise ProviderError(
                            self.name, FailureKind.UNAVAILABLE, upstream_code=_safe_code(event)
                        )
                    usage = parse_usage(event.get("usage")) or usage
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    raw = choices[0].get("delta") or {}
                    calls = tuple(
                        tracker.normalise(item, position)
                        for position, item in enumerate(raw.get("tool_calls") or [])
                    )
                    finish = parse_finish(choices[0].get("finish_reason"), tracker.any) or finish
                except (ValueError, LookupError, TypeError, AttributeError):
                    raise ProviderError(self.name, FailureKind.INVALID_RESPONSE) from None
                if raw.get("content") or raw.get("refusal") or calls:
                    yield Delta(
                        content=raw.get("content") or None,
                        refusal=raw.get("refusal") or None,
                        tool_calls=calls,
                    )
        if finish is None:
            # Cut off mid-answer. Passing it on as complete would hide the failure.
            raise ProviderError(self.name, FailureKind.CONNECTION)
        yield Delta(finish_reason=finish)
        if usage:
            yield Delta(usage=usage)

    def _transport_error(self, error: httpx.HTTPError) -> ProviderError:
        timed_out = isinstance(error, httpx.TimeoutException)
        return ProviderError(
            self.name,
            FailureKind.TIMEOUT if timed_out else FailureKind.CONNECTION,
            unsent=isinstance(error, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout),
        )

    def _status_error(self, response: httpx.Response, body: bytes) -> ProviderError:
        status = response.status_code
        try:
            code = _safe_code(json.loads(body))
        except ValueError:
            code = None
        if status in (401, 403) or b"API_KEY_INVALID" in body or b"API key not valid" in body:
            kind = FailureKind.CREDENTIALS
        elif status == 404:
            kind = FailureKind.MODEL_NOT_FOUND
        elif status == 408:
            kind = FailureKind.TIMEOUT
        elif status == 429:
            kind = FailureKind.RATE_LIMITED
        elif code in self.model_faults:
            kind = FailureKind.INVALID_RESPONSE
        elif 400 <= status < 500:
            kind = FailureKind.REJECTED
        elif status >= 500:
            kind = FailureKind.UNAVAILABLE
        else:
            kind = FailureKind.INVALID_RESPONSE
        retry = response.headers.get("retry-after", "")
        return ProviderError(
            self.name,
            kind,
            status=status,
            upstream_code=code,
            retry_after=float(retry) if re.fullmatch(r"\d{1,6}(\.\d+)?", retry) else None,
        )


async def _read_limited(response: httpx.Response) -> bytes:
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) >= ERROR_BODY_LIMIT:
            break
    return body[:ERROR_BODY_LIMIT]


def _safe_code(body: Any) -> str | None:
    """The provider's short error code, only if it really looks like one."""
    if isinstance(body, list) and body:
        body = body[0]
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None
    code = error.get("status") or error.get("code")
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z_]{1,64}", code) else None
