"""OpenAI Chat Completions."""

from typing import Any

from apps.gateway.providers.compatible import CompatibleProvider
from apps.gateway.providers.types import ProviderCall
from shared.providers import ProviderName


class OpenAIProvider(CompatibleProvider):
    name = ProviderName.OPENAI

    def prepare(self, call: ProviderCall) -> dict[str, Any]:
        body: dict[str, Any] = call.payload | {"model": call.model.id, "store": False}
        uses_tools = body.get("tools") or any(m.get("tool_calls") for m in body["messages"])
        if call.model.tools_reasoning_effort and uses_tools:
            body["reasoning_effort"] = call.model.tools_reasoning_effort
        # Gemini's signatures mean nothing here, and unknown fields are refused.
        body["messages"] = [_without_signatures(message) for message in body["messages"]]
        return body


def _without_signatures(message: dict[str, Any]) -> dict[str, Any]:
    if not message.get("tool_calls"):
        return message
    calls = [
        {key: value for key, value in tool_call.items() if key != "extra_content"}
        for tool_call in message["tool_calls"]
    ]
    return message | {"tool_calls": calls}
