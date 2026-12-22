"""A/B experiments on one prompt: who gets which version, and how two rates are compared.

The unit of assignment is a team, or a pseudonymous session within a team when the caller sends
`tomato.session`. A unit is hashed with the experiment's own random salt, so:

- the same unit always gets the same variant for the life of the experiment;
- two experiments split the same units independently;
- the session itself is never stored. Traces keep a short pseudonym, from the same salted hash, so
  distinct units can be counted. Without the salt it cannot be turned back into the session.

Variants are fixed when an experiment starts. Changing a split would move units between variants
and spoil the comparison, so a new split is a new experiment.
"""

import hashlib
import hmac
import math
import uuid
from dataclasses import dataclass
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

BUCKETS = 10_000
VariantName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
ExperimentName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
# Opaque. Letters, digits and a few marks only, so an email address or a sentence cannot be sent.
Session = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{8,128}$")]


class Variant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: VariantName
    version: int = Field(ge=1, le=2**31 - 1, description="A version of the experiment's prompt")
    weight: int = Field(ge=1, le=99, description="Percent of units")


class Split(BaseModel):
    """The first variant is the control: the one the others are compared with."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    variants: list[Variant] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def _is_a_split(self) -> Self:
        if sum(v.weight for v in self.variants) != 100:
            raise ValueError("the weights must add up to 100")
        if len({v.name for v in self.variants}) != len(self.variants):
            raise ValueError("each variant needs its own name")
        if len({v.version for v in self.variants}) != len(self.variants):
            raise ValueError("each variant needs its own prompt version")
        return self


@dataclass(frozen=True)
class Assignment:
    variant: Variant
    unit: str  # pseudonym, 16 hex characters


def unit_hash(salt: bytes, team_id: uuid.UUID, session: str | None) -> bytes:
    unit = str(team_id) if session is None else f"{team_id}/{session}"
    return hmac.new(salt, unit.encode(), hashlib.sha256).digest()


def assign(split: Split, salt: bytes, team_id: uuid.UUID, session: str | None) -> Assignment:
    digest = unit_hash(salt, team_id, session)
    bucket = int.from_bytes(digest[:8], "big") % BUCKETS
    edge = 0
    for variant in split.variants:
        edge += variant.weight * BUCKETS // 100
        if bucket < edge:
            return Assignment(variant, digest[8:16].hex())
    raise AssertionError("weights add up to 100")


# Comparing rates. Wilson intervals behave at 0 and 100%, where the textbook interval does not.

Z95 = 1.959963984540054


@dataclass(frozen=True)
class Interval:
    rate: float
    low: float
    high: float


def wilson(successes: int, total: int, z: float = Z95) -> Interval | None:
    if total == 0:
        return None
    p = successes / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return Interval(p, max(0.0, centre - half), min(1.0, centre + half))


def difference(successes: int, total: int, base_successes: int, base_total: int) -> Interval | None:
    """This rate minus the control's, with Newcombe's 95% interval built from two Wilson ones."""
    this, base = wilson(successes, total), wilson(base_successes, base_total)
    if this is None or base is None:
        return None
    diff = this.rate - base.rate
    low = diff - math.sqrt((this.rate - this.low) ** 2 + (base.high - base.rate) ** 2)
    high = diff + math.sqrt((this.high - this.rate) ** 2 + (base.rate - base.low) ** 2)
    return Interval(diff, low, high)
