"""Google Gemini through its OpenAI-compatible endpoint."""

from typing import Any

from apps.gateway.providers.compatible import CompatibleProvider
from apps.gateway.providers.types import ProviderCall
from shared.providers import ProviderName

# Gemini 3 and later refuse a tool call in the history that has no signature. Google documents
# this value for calls that never had one, for example after another model made them.
# https://ai.google.dev/gemini-api/docs/thought-signatures?generate-content=true
PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"


class GeminiProvider(CompatibleProvider):
    name = ProviderName.GEMINI

    def prepare(self, call: ProviderCall) -> dict[str, Any]:
        body: dict[str, Any] = call.payload | {"model": call.model.id}
        if "max_completion_tokens" in body:
            body["max_tokens"] = body.pop("max_completion_tokens")
        body["messages"] = [_to_gemini(message) for message in body["messages"]]
        return body


def _to_gemini(message: dict[str, Any]) -> dict[str, Any]:
    if message["role"] == "developer":
        return message | {"role": "system"}
    calls = message.get("tool_calls")
    # Only the first of several parallel calls carries a signature.
    if not calls or calls[0].get("extra_content"):
        return message
    signature = {"google": {"thought_signature": PLACEHOLDER_SIGNATURE}}
    return message | {"tool_calls": [calls[0] | {"extra_content": signature}, *calls[1:]]}
