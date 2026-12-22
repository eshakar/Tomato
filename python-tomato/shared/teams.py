"""Team settings shared by the control API, which writes them, and the gateway, which reads them."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

# PostgreSQL channel written by triggers in migration 0002. The payload is a team id.
CONFIG_CHANNEL = "tomato_config"


class TeamKind(StrEnum):
    STANDARD = "standard"
    EVALUATOR = "evaluator"
    EVAL_RUN = "eval_run"  # made by the eval worker for one run, with that run's budget
    SHADOW = "shadow"  # holds one team's shadow-traffic budget, apart from its own (shadow.py)


class RouteStrategy(StrEnum):
    CHEAPEST = "cheapest"
    FASTEST = "fastest"
    BEST_QUALITY = "best_quality"


def _normalise_topics(topics: list[str]) -> list[str]:
    cleaned = (" ".join(topic.split()).casefold() for topic in topics)
    return list(dict.fromkeys(topic for topic in cleaned if topic))


Rpm = Annotated[int, Field(ge=0, le=1_000_000)]
TokenCap = Annotated[int, Field(ge=0, le=10**15)]
BudgetInr = Annotated[Decimal, Field(ge=0, le=10**9, decimal_places=8)]
CacheTtl = Annotated[int, Field(ge=1, le=30 * 24 * 3600)]
Similarity = Annotated[Decimal, Field(ge=Decimal("0.5"), le=1, decimal_places=3)]
ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Topic = Annotated[str, StringConstraints(max_length=100)]
AllowedModels = Annotated[list[ModelName], Field(max_length=100)]
BlockedTopics = Annotated[list[Topic], Field(max_length=100), AfterValidator(_normalise_topics)]


class TeamConfig(BaseModel):
    """Effective settings. The defaults here are the defaults for every new team."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    rpm: Rpm = 60
    monthly_token_cap: TokenCap | None = Field(default=2_000_000, description="null: no token cap")
    monthly_budget_inr: BudgetInr = Decimal(500)
    route_strategy: RouteStrategy = RouteStrategy.CHEAPEST
    allowed_models: AllowedModels = Field(default=[], description="Empty: every configured model")
    cache_enabled: bool = True
    cache_ttl_seconds: CacheTtl = 3600
    # Chosen from measurements: docs/architecture.md, "Semantic cache".
    cache_similarity_threshold: Similarity = Decimal("0.85")
    blocked_topics: BlockedTopics = []


class TeamConfigPatch(BaseModel):
    """Only the fields that are present change."""

    model_config = ConfigDict(extra="forbid")

    rpm: Rpm | None = None
    monthly_token_cap: TokenCap | None = None
    monthly_budget_inr: BudgetInr | None = None
    route_strategy: RouteStrategy | None = None
    allowed_models: AllowedModels | None = None
    cache_enabled: bool | None = None
    cache_ttl_seconds: CacheTtl | None = None
    cache_similarity_threshold: Similarity | None = None
    blocked_topics: BlockedTopics | None = None

    @model_validator(mode="after")
    def _null_only_where_it_means_something(self) -> Self:
        for name in self.model_fields_set - {"monthly_token_cap"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self
