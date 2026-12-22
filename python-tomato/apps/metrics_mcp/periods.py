"""Calendar days in the billing time zone (Asia/Kolkata by default), as exact UTC instants.

"Yesterday" in Kolkata runs from 00:00 to 24:00 IST, which is 18:30 UTC the day before to 18:30
UTC. The control API takes instants, so the day boundaries are decided here, once.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MAX_DAYS = 92  # the control API's longest range
_DAY = r"\d{4}-\d{2}-\d{2}"
_RANGE = re.compile(rf"({_DAY})\s*(?:\.\.|to)\s*({_DAY})")


class PeriodError(ValueError):
    """A period that cannot be read. The message says what can."""


@dataclass(frozen=True)
class Period:
    first: date
    last: date  # included
    zone: ZoneInfo

    @property
    def start(self) -> datetime:
        return datetime.combine(self.first, time(), self.zone).astimezone(UTC)

    @property
    def end(self) -> datetime:
        """Not included: midnight after the last day."""
        return datetime.combine(self.last + timedelta(days=1), time(), self.zone).astimezone(UTC)

    def describe(self) -> str:
        days = self.first.isoformat()
        if self.last != self.first:
            days += f" to {self.last.isoformat()}"
        return f"{days}, {self.zone.key} calendar days"


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise PeriodError(f"{text!r} is not a date such as 2026-12-21") from None


def read_period(text: str, today: date, zone: ZoneInfo) -> Period:
    """`today`, `yesterday`, `last 7 days` (up to and including today), one date, or two dates
    joined by `..` or `to`. `today` is the date in the billing time zone."""
    words = " ".join(text.strip().lower().split())
    if words == "today":
        first = last = today
    elif words == "yesterday":
        first = last = today - timedelta(days=1)
    elif match := re.fullmatch(r"last (\d{1,3}) days?", words):
        count = int(match.group(1))
        if count < 1:
            raise PeriodError("`last N days` needs N of at least 1")
        first, last = today - timedelta(days=count - 1), today
    elif match := _RANGE.fullmatch(words):
        first, last = _day(match.group(1)), _day(match.group(2))
    elif re.fullmatch(_DAY, words):
        first = last = _day(words)
    else:
        raise PeriodError(
            "Give `today`, `yesterday`, `last 7 days`, a date such as 2026-12-21, "
            "or two dates such as 2026-12-01..2026-12-21"
        )
    if last < first:
        raise PeriodError("The first date must not be after the last")
    if first > today:
        raise PeriodError(f"{first.isoformat()} has not started yet in {zone.key}")
    if (last - first).days + 1 > MAX_DAYS:
        raise PeriodError(f"A period can be at most {MAX_DAYS} days")
    return Period(first, last, zone)


def today_in(zone: ZoneInfo, now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(zone).date()
