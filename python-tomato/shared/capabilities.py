"""What is not built yet. Delete an entry only when its phase passes its acceptance checks."""

from shared.contracts import PlannedCapability

NOT_IMPLEMENTED: tuple[PlannedCapability, ...] = (
    PlannedCapability(name="Refund agent", phase=9),
    PlannedCapability(name="Operations console", phase=10),
)
