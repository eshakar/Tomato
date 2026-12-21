"""What is not built yet. Delete an entry only when its phase passes its acceptance checks."""

from shared.contracts import PlannedCapability

NOT_IMPLEMENTED: tuple[PlannedCapability, ...] = (
    PlannedCapability(name="Teams, API keys and evaluator hooks", phase=1),
    PlannedCapability(name="Chat completions through two providers", phase=2),
    PlannedCapability(name="Routing and outage recovery", phase=3),
    PlannedCapability(name="Guardrails and safe output", phase=4),
    PlannedCapability(name="Rate limits, budgets and rupee accounting", phase=5),
    PlannedCapability(name="Semantic cache", phase=6),
    PlannedCapability(name="Request traces", phase=7),
    PlannedCapability(name="Prompt registry and evals", phase=8),
    PlannedCapability(name="Refund agent", phase=9),
    PlannedCapability(name="Operations console", phase=10),
)
