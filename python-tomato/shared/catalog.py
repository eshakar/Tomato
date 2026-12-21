"""Which models exist and what each can do. Data lives in catalog.json, or TOMATO_CATALOG_PATH.

Prices and exchange rates here are what teams are charged. Quality scores and starting latencies
only rank models.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shared.providers import ProviderName

DEFAULT_PATH = Path(__file__).with_name("catalog.json")
SMALLEST_INR = Decimal("0.000000000001")  # what the database stores


class Price(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    effective_from: date  # UTC
    input_usd_per_million: Decimal = Field(ge=0)
    output_usd_per_million: Decimal = Field(ge=0)
    # Both replace the input price for those tokens. Without them the input price applies.
    cached_input_usd_per_million: Decimal | None = Field(default=None, ge=0)
    cache_write_usd_per_million: Decimal | None = Field(default=None, ge=0)


class ExchangeRate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    effective_from: date  # UTC
    usd_inr: Decimal = Field(gt=0)
    source: str = ""


class LongContext(BaseModel):
    """Longer prompts cost more, for the whole request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    above_input_tokens: int
    input_multiplier: Decimal
    output_multiplier: Decimal


class Rates(BaseModel):
    """Everything needed to price one call. Stored with each attempt, so a later change to the
    catalogue never changes what an earlier call cost."""

    model_config = ConfigDict(frozen=True)

    pricing_version: str
    price: Price
    long_context: LongContext | None
    exchange: ExchangeRate

    def cost_inr(
        self, input_tokens: int, output_tokens: int, *, cached: int = 0, cache_write: int = 0
    ) -> Decimal:
        """Cached and cache-write tokens are part of input_tokens, and are not counted twice."""
        price = self.price
        cached = min(cached, input_tokens)
        cache_write = min(cache_write, input_tokens - cached)
        cached_price = price.cached_input_usd_per_million
        write_price = price.cache_write_usd_per_million
        cost_in = (
            (input_tokens - cached - cache_write) * price.input_usd_per_million
            + cached * (price.input_usd_per_million if cached_price is None else cached_price)
            + cache_write * (price.input_usd_per_million if write_price is None else write_price)
        )
        cost_out = output_tokens * price.output_usd_per_million
        if self.long_context and input_tokens > self.long_context.above_input_tokens:
            cost_in *= self.long_context.input_multiplier
            cost_out *= self.long_context.output_multiplier
        inr = (cost_in + cost_out) / 1_000_000 * self.exchange.usd_inr
        return inr.quantize(SMALLEST_INR, ROUND_HALF_UP)

    def ceiling_inr(self, input_tokens: int, output_tokens: int) -> Decimal:
        """The most this many tokens could cost: all of the input at its dearest price."""
        writing = self.cost_inr(input_tokens, output_tokens, cache_write=input_tokens)
        return max(writing, self.cost_inr(input_tokens, output_tokens))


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
            input_tokens <= self.input_limit and input_tokens + output_tokens <= self.context_window
        )

    @property
    def input_limit(self) -> int:
        return self.max_input_tokens or self.context_window

    def supports(self, *, tools: bool, reasoning_effort: str | None) -> bool:
        if reasoning_effort is not None and reasoning_effort not in self.reasoning_efforts:
            return False
        if not tools:
            return True
        return self.tools and self.tools_reasoning_effort in (None, reasoning_effort or "none")


class Catalog(BaseModel):
    model_config = ConfigDict(frozen=True)

    pricing_version: str
    exchange_rates: tuple[ExchangeRate, ...] = Field(min_length=1)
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

    def rates(self, model: ModelSpec, day: date) -> Rates:
        return Rates(
            pricing_version=self.pricing_version,
            price=_in_force(model.prices, day),
            long_context=model.long_context,
            exchange=_in_force(self.exchange_rates, day),
        )

    def find(self, name: str) -> ModelSpec | None:
        return next((model for model in self.models if name in _names(model)), None)


def _in_force[T: (Price, ExchangeRate)](dated: tuple[T, ...], day: date) -> T:
    """The latest one that has started, or the first one if none has."""
    ordered = sorted(dated, key=lambda item: item.effective_from)
    started = [item for item in ordered if item.effective_from <= day]
    return started[-1] if started else ordered[0]


def _names(model: ModelSpec) -> set[str]:
    return {model.id, f"{model.provider}/{model.id}", *model.aliases}


def load_catalog(path: Path | None = None) -> Catalog:
    return Catalog.model_validate_json((path or DEFAULT_PATH).read_bytes())
