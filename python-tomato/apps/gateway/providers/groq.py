"""Groq through its OpenAI-compatible endpoint.

https://console.groq.com/docs/openai lists what it refuses: logprobs, top_logprobs and logit_bias
(the gateway refuses those itself), n other than 1, and messages[].name, which is removed here.
"""

from typing import Any

from apps.gateway.providers.compatible import CompatibleProvider
from apps.gateway.providers.types import ProviderCall
from shared.providers import ProviderName


class GroqProvider(CompatibleProvider):
    name = ProviderName.GROQ
    # Groq answers 400 when the model wrote a broken tool call or broken JSON. Its examples retry.
    # https://console.groq.com/docs/tool-use/local-tool-calling
    model_faults = frozenset({"tool_use_failed", "output_parse_failed", "json_validate_failed"})

    def prepare(self, call: ProviderCall) -> dict[str, Any]:
        # gpt-oss returns its reasoning text unless told not to. The gateway never passes it on,
        # so it would only travel. https://console.groq.com/docs/reasoning
        body: dict[str, Any] = call.payload | {"model": call.model.id, "include_reasoning": False}
        body["messages"] = [_to_groq(message) for message in body["messages"]]
        return body


def _to_groq(message: dict[str, Any]) -> dict[str, Any]:
    message = {key: value for key, value in message.items() if key != "name"}
    if message["role"] == "developer":  # not documented as accepted, unlike system
        message["role"] = "system"
    if calls := message.get("tool_calls"):
        # Gemini's signatures mean nothing here.
        message["tool_calls"] = [
            {key: value for key, value in call.items() if key != "extra_content"} for call in calls
        ]
    return message
