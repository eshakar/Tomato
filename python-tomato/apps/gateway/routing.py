"""Which models may answer a request, in what order, and why. Makes no provider calls."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from apps.gateway.chat_request import ChatRequest
from apps.gateway.errors import GatewayError
from apps.gateway.metering import Hold
from apps.gateway.providers.types import Usage
from shared.catalog import Catalog, ModelSpec
from shared.providers import ProviderName
from shared.teams import RouteStrategy

EXPECTED_OUTPUT_TOKENS = 500  # what "cheapest" assumes, unless the request allows less
SPEED_STEP_MS = 25  # smaller differences are noise, and must not reorder models


@dataclass
class Attempt:
    model: ModelSpec
    outcome: str = "started"  # then ok, chaos, cancelled, invalid_output or a FailureKind
    status: int | None = None
    duration_ms: int | None = None
    # Every generation is paid for, including one that is later replaced. For a stream, the usage
    # and cost are only known once it has ended.
    hold: Hold | None = None

    @property
    def usage(self) -> Usage | None:
        return self.hold.usage if self.hold else None

    @property
    def cost_inr(self) -> Decimal | None:
        return self.hold.cost_inr if self.hold else None


@dataclass
class Route:
    """The decision and what came of it. Holds no request content, so it is safe to record."""

    strategy: RouteStrategy
    requested: str
    chaos: ProviderName | None
    ranked: list[ModelSpec]
    considered: list[dict[str, Any]]
    attempts: list[Attempt] = field(default_factory=list)
    skipped_open: list[str] = field(default_factory=list)
    over_limit: list[str] = field(default_factory=list)

    @property
    def used_fallback(self) -> bool:
        first = next((note["model"] for note in self.considered if note.get("rank") == 1), None)
        return any(attempt.model.id != first for attempt in self.attempts)

    def decision(self) -> dict[str, Any]:
        return {
            "considered": self.considered,
            "breaker_open": self.skipped_open,
            "over_limit": self.over_limit,
        }

    def record(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "requested": self.requested,
            "chaos": self.chaos.value if self.chaos else None,
            **self.decision(),
            "attempts": [
                {
                    "provider": attempt.model.provider.value,
                    "model": attempt.model.id,
                    "outcome": attempt.outcome,
                    "status": attempt.status,
                    "duration_ms": attempt.duration_ms,
                    "prompt_tokens": attempt.usage and attempt.usage.prompt_tokens,
                    "completion_tokens": attempt.usage and attempt.usage.completion_tokens,
                    "cost_inr": None if attempt.cost_inr is None else str(attempt.cost_inr),
                }
                for attempt in self.attempts
            ],
        }

    def headers(self) -> dict[str, str]:
        tried = [f"{a.model.provider}/{a.model.id}={a.outcome}" for a in self.attempts]
        return {
            "X-Tomato-Route": self.strategy.value,
            "X-Tomato-Attempts": ", ".join(tried) or "none",
        }


def parse_chaos(header: str | None, *, enabled: bool) -> ProviderName | None:
    """X-Tomato-Chaos: fail-provider=<name>. Has no effect at all unless evaluation is enabled."""
    if not enabled or header is None or not header.strip():
        return None
    action, _, name = header.partition("=")
    try:
        if action.strip().lower() != "fail-provider":
            raise ValueError
        return ProviderName(name.strip().lower())
    except ValueError:
        # Refused, because ignoring a typo would make a chaos test look like a pass.
        names = ", ".join(ProviderName)
        raise GatewayError(
            400,
            "invalid_chaos_header",
            f"X-Tomato-Chaos must be fail-provider=<name>, where name is one of: {names}",
        ) from None


def _unsuitable(model: ModelSpec, chat: ChatRequest, allowed: list[str], tokens: int) -> str | None:
    if allowed and model.id not in allowed:
        return "not_allowed_for_team"
    if chat.uses_tools and not model.tools:
        return "no_tool_support"
    if not model.supports(tools=chat.uses_tools, reasoning_effort=chat.reasoning_effort):
        return "reasoning_effort_not_supported"
    if not model.fits(tokens, chat.output_limit or 0):
        return "context_window_too_small"
    return None


def plan_route(
    catalog: Catalog,
    chat: ChatRequest,
    *,
    strategy: RouteStrategy,
    allowed: list[str],
    measured_ttft_ms: Mapping[str, float],
    today: date,
    chaos: ProviderName | None = None,
    strict: bool = False,
) -> Route:
    """Filters, then ranks. A known requested model leads if it survives the filters. Any other
    name, including "auto", simply means the team's strategy. With `strict`, only the requested
    model may answer, so it has to be a known one."""
    tokens = chat.estimated_input_tokens
    wanted = catalog.find(chat.model)
    if strict and wanted is None:
        raise GatewayError(
            400, "unknown_model", "strict_model needs the name of a known model.", param="model"
        )
    considered: list[dict[str, Any]] = []
    scored: list[tuple[tuple[Any, ...], ModelSpec, dict[str, Any]]] = []
    for model in catalog.models:
        note: dict[str, Any] = {"model": model.id}
        considered.append(note)
        if strict and model != wanted:
            note["skipped"] = "not_requested"
            continue
        if reason := _unsuitable(model, chat, allowed, tokens):
            note["skipped"] = reason
            continue
        output = min(EXPECTED_OUTPUT_TOKENS, chat.output_limit or EXPECTED_OUTPUT_TOKENS)
        cost = catalog.rates(model, today).cost_inr(tokens, output)
        ttft = measured_ttft_ms.get(model.id)
        speed = model.cold_start_ttft_ms if ttft is None else ttft
        score: tuple[Any, ...]
        if strategy is RouteStrategy.CHEAPEST:
            score = (cost, -model.quality_score)
            note["estimated_inr"] = f"{cost:.6f}"
        elif strategy is RouteStrategy.FASTEST:
            score = (round(speed / SPEED_STEP_MS), cost)
            note["ttft_ms"] = round(speed)
            note["ttft_source"] = "assumed" if ttft is None else "measured"
        else:
            score = (-model.quality_score, cost)
            note["quality_score"] = model.quality_score
            note["quality_version"] = catalog.quality_version
        # The name settles any remaining tie, so equal models always rank the same way.
        scored.append(((model != wanted, *score, model.id), model, note))
    scored.sort(key=lambda item: item[0])

    if not scored:
        raise GatewayError(
            400,
            "no_compatible_model",
            "None of the models this team may use supports this request's length, tools and "
            "reasoning_effort.",
        )
    route = Route(
        strategy=strategy,
        # An unknown name is the caller's free text, so it is not repeated.
        requested=wanted.id if wanted else "auto" if chat.model == "auto" else "unknown",
        chaos=chaos,
        ranked=[],
        considered=considered,
    )
    for rank, (_, model, note) in enumerate(scored, start=1):
        note["rank"] = rank
        if model.provider is chaos:
            note["skipped"] = "chaos"
        else:
            route.ranked.append(model)
    # Recorded as a failed first attempt, so the trace shows a fallback, but nothing was called.
    if scored[0][1].provider is chaos:
        route.attempts.append(Attempt(scored[0][1], outcome="chaos", duration_ms=0))
    return route
