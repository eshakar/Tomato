"""Shadow traffic: what a team opts in to, and how paired results are summarised.

A sampled copy of an answered request goes to a candidate model after the production answer has
been sent. The pair is compared only by numbers (time, cost from the ledger, how close the two
answers are in meaning, and automatic checks); neither answer is kept.
"""

import math
import statistics
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from shared.teams import BudgetInr, ModelName

Z95 = 1.959963984540054


class ShadowSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelName = Field(description="The candidate, from the catalog")
    sample_rate: float = Field(gt=0, le=1, description="Share of eligible requests copied")
    monthly_budget_inr: BudgetInr = Field(
        description="Shadow spending limit, apart from the team's"
    )
    enabled: bool = True


class ShadowStatus(StrEnum):
    ANSWERED = "answered"
    FAILED = "failed"  # every attempt at the candidate failed
    OVER_BUDGET = "over_budget"  # the shadow budget or token cap was reached
    PAUSED = "paused"  # the candidate's breaker was not closed, so it was not called
    UNSUPPORTED = "unsupported"  # the candidate cannot take this request


# Why a request was not copied. Counted, never stored per request.
INELIGIBLE = (
    "cache_hit",
    "tools",
    "chaos",
    "same_model",
    "no_text",
)


@dataclass(frozen=True)
class Paired:
    """The mean of per-pair differences, with a normal 95% interval, and their median."""

    n: int
    mean: float
    low: float
    high: float
    median: float


def paired(differences: list[float]) -> Paired | None:
    if not differences:
        return None
    n = len(differences)
    mean = statistics.fmean(differences)
    half = Z95 * statistics.stdev(differences) / math.sqrt(n) if n > 1 else math.inf
    return Paired(n, mean, mean - half, mean + half, statistics.median(differences))


def cosine(a: list[float], b: list[float]) -> float:
    """The encoder scales vectors to length 1, so this is their dot product, clipped."""
    return max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b, strict=True))))


def as_float(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None
