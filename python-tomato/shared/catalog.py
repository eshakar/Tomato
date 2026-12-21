"""Which models exist and what each can do. Data lives in catalog.json, or TOMATO_CATALOG_PATH.

Prices, the exchange rate, quality scores and starting latencies here only rank models. Phase 05
does the accounting.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shared.providers import ProviderName

DEFAULT_PATH = Path(__file__).with_name("catalog.json")


class Price(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    effective_from: date  # UTC
    input_usd_per_million: Decimal = Field(ge=0)
    output_usd_per_million: Decimal = Field(ge=0)


class LongContext(BaseModel):
    """Longer prompts cost more, for the whole request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    above_input_tokens: int
    input_multiplier: Decimal
    output_multiplier: Decimal


class ModelSpec(BaseModel):
    """`id` is both the public name and the name sent to the provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    provider: ProviderName
    aliases: tuple[str, ...] = ()
    context_window: int
    max_output_tokens: int
    max_input_tokens: int | None = None  # when smaller than the context window
    # Function calling through Chat Completions, which can be narrower than the model itself.
    tools: bool
    # If set, tools work only with this reasoning effort.
    tools_reasoning_effort: str | None = None
    reasoning_efforts: tuple[str, ...]
    # Optional hints the provider rejects for this model. Dropped, and reported in a header.
    unsupported_params: frozenset[str] = frozenset()
    prices: tuple[Price, ...] = Field(min_length=1)
    long_context: LongContext | None = None
    # Both are operator settings, not measurements. See "assumptions" in catalog.json.
    quality_score: int = Field(ge=0, le=100)
    cold_start_ttft_ms: int = Field(gt=0)

    def fits(self, input_tokens: int, output_tokens: int) -> bool:
        output_tokens = min(output_tokens, self.max_output_tokens)
        return (
            input_tokens <= (self.max_input_tokens or self.context_window)
            and input_tokens + output_tokens <= self.context_window
        )

    def price_on(self, day: date) -> Price:
        ordered = sorted(self.prices, key=lambda price: price.effective_from)
        started = [price for price in ordered if price.effective_from <= day]
        return started[-1] if started else ordered[0]

    def cost_usd(self, input_tokens: int, output_tokens: int, day: date) -> Decimal:
        price = self.price_on(day)
        cost_in = price.input_usd_per_million * input_tokens
        cost_out = price.output_usd_per_million * output_tokens
        if self.long_context and input_tokens > self.long_context.above_input_tokens:
            cost_in *= self.long_context.input_multiplier
            cost_out *= self.long_context.output_multiplier
        return (cost_in + cost_out) / 1_000_000

    def supports(self, *, tools: bool, reasoning_effort: str | None) -> bool:
        if reasoning_effort is not None and reasoning_effort not in self.reasoning_efforts:
            return False
        if not tools:
            return True
        return self.tools and self.tools_reasoning_effort in (None, reasoning_effort or "none")


class Catalog(BaseModel):
    model_config = ConfigDict(frozen=True)

    usd_inr: Decimal = Field(gt=0)
    quality_version: str
    models: tuple[ModelSpec, ...]

    @model_validator(mode="after")
    def _names_are_unique_and_every_provider_is_present(self) -> Self:
        names = [name for model in self.models for name in _names(model)]
        if len(names) != len(set(names)):
            raise ValueError("two models share a name or alias")
        if missing := set(ProviderName) - {model.provider for model in self.models}:
            raise ValueError(f"no model for: {', '.join(sorted(missing))}")
        return self

    def find(self, name: str) -> ModelSpec | None:
        return next((model for model in self.models if name in _names(model)), None)


def _names(model: ModelSpec) -> set[str]:
    return {model.id, f"{model.provider}/{model.id}", *model.aliases}


def load_catalog(path: Path | None = None) -> Catalog:
    return Catalog.model_validate_json((path or DEFAULT_PATH).read_bytes())
