"""Which models exist and what each can do. Data lives in catalog.json, or TOMATO_CATALOG_PATH.

Order matters: until Phase 03 ranks models, the first compatible one wins.
"""

from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from shared.providers import ProviderName

DEFAULT_PATH = Path(__file__).with_name("catalog.json")


class ModelSpec(BaseModel):
    """`id` is both the public name and the name sent to the provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    provider: ProviderName
    aliases: tuple[str, ...] = ()
    context_window: int
    max_output_tokens: int
    # Function calling through Chat Completions, which can be narrower than the model itself.
    tools: bool
    # If set, tools work only with this reasoning effort.
    tools_reasoning_effort: str | None = None
    reasoning_efforts: tuple[str, ...]
    # Optional hints the provider rejects for this model. Dropped, and reported in a header.
    unsupported_params: frozenset[str] = frozenset()

    def supports(self, *, tools: bool, reasoning_effort: str | None) -> bool:
        if reasoning_effort is not None and reasoning_effort not in self.reasoning_efforts:
            return False
        if not tools:
            return True
        return self.tools and self.tools_reasoning_effort in (None, reasoning_effort or "none")


class Catalog(BaseModel):
    model_config = ConfigDict(frozen=True)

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

    def candidates(
        self,
        requested: str,
        *,
        allowed: list[str],
        tools: bool,
        reasoning_effort: str | None,
    ) -> list[ModelSpec]:
        """Compatible models, best first. A known requested model leads if the team may use it;
        any other name, including "auto", simply means the team's route policy."""
        usable = [
            model
            for model in self.models
            if (not allowed or model.id in allowed)
            and model.supports(tools=tools, reasoning_effort=reasoning_effort)
        ]
        wanted = self.find(requested)
        return sorted(usable, key=lambda model: model != wanted)


def _names(model: ModelSpec) -> set[str]:
    return {model.id, f"{model.provider}/{model.id}", *model.aliases}


def load_catalog(path: Path | None = None) -> Catalog:
    return Catalog.model_validate_json((path or DEFAULT_PATH).read_bytes())
