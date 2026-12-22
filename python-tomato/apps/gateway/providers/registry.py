"""Builds one adapter per provider, each with its own connections for the whole process."""

import httpx

from apps.gateway.providers.compatible import CompatibleProvider
from apps.gateway.providers.fixture import FixtureTransport
from apps.gateway.providers.gemini import GeminiProvider
from apps.gateway.providers.openai import OpenAIProvider
from apps.gateway.providers.pool import provider_transport
from apps.gateway.providers.types import Provider
from shared.config import GatewaySettings, ProviderMode
from shared.providers import ProviderName

ADAPTERS: dict[ProviderName, type[CompatibleProvider]] = {
    ProviderName.OPENAI: OpenAIProvider,
    ProviderName.GEMINI: GeminiProvider,
}


def build_providers(settings: GatewaySettings) -> dict[ProviderName, Provider]:
    connections = {
        ProviderName.OPENAI: (settings.openai_base_url, settings.openai_api_key),
        ProviderName.GEMINI: (settings.gemini_base_url, settings.gemini_api_key),
    }
    providers: dict[ProviderName, Provider] = {}
    for name, adapter in ADAPTERS.items():
        base_url, key = connections[name]
        if settings.provider_mode is ProviderMode.FIXTURE:
            client = httpx.AsyncClient(
                base_url="http://fixture.invalid/", transport=FixtureTransport(name)
            )
        else:
            if key is None:  # settings validation already refuses this
                raise RuntimeError(f"no API key for {name.value}")
            client = httpx.AsyncClient(
                base_url=base_url,
                headers={"Authorization": f"Bearer {key.get_secret_value()}"},
                timeout=httpx.Timeout(settings.provider_idle_timeout_seconds, connect=5),
                transport=provider_transport(),
                trust_env=False,
            )
        providers[name] = adapter(client, settings.provider_response_timeout_seconds)
    return providers
