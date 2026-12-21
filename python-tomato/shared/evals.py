"""What the control API and the eval worker agree on: states, and how an answer is scored."""

from enum import StrEnum

MAX_REPLY_CHARS = 200


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"  # every case was tried, also if some of them failed
    CANCELLED = "cancelled"
    FAILED = "failed"  # the run itself could not be carried out


class CaseStatus(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"  # by the right model and prompt version, whatever it said
    FAILED = "failed"
    SKIPPED = "skipped"  # never tried, because the run ended first


OPEN_RUNS = (RunStatus.QUEUED.value, RunStatus.RUNNING.value)


def normalise(text: str) -> str:
    """Forgives case, spaces around the text, quotes and a full stop. Nothing else: "I think it is
    eligible" is not the label "eligible"."""
    return text.strip().strip("\"'`*.").strip().casefold()


def read_label(reply: str, labels: list[str]) -> str | None:
    """The label a reply gives, or None if it is not exactly one of them."""
    found = normalise(reply)
    return next((label for label in labels if normalise(label) == found), None)
