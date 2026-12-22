"""Measures how well the redactor finds personal details in made-up Hindi and mixed-script text.

    python -m devtools.redaction_eval [--set heldout|dev] [--show]

Each case lists the exact text that should be replaced and its kind. A replacement is correct only
when it covers exactly that text with the right kind: a partial one still leaks digits, so it
counts as a miss and a false alarm. Cases with no details are benign numbers that must stay.

The held-out set was written before the patterns it measures were changed, and is never used to
tune them; the development set is. Both are synthetic and were written by the same author, so the
figures describe these patterns on these kinds of text, not real traffic.
"""

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from shared.redaction import details

CASES = Path(__file__).parent / "redaction_cases"
SETS = ("heldout", "dev")

Span = tuple[int, int, str]


@dataclass(frozen=True)
class Case:
    group: str
    text: str
    expected: tuple[Span, ...]


@dataclass
class Score:
    correct: int = 0
    false_alarms: int = 0
    missed: int = 0

    def add(self, other: "Score") -> None:
        self.correct += other.correct
        self.false_alarms += other.false_alarms
        self.missed += other.missed

    @property
    def precision(self) -> float | None:
        found = self.correct + self.false_alarms
        return self.correct / found if found else None

    @property
    def recall(self) -> float | None:
        wanted = self.correct + self.missed
        return self.correct / wanted if wanted else None


@dataclass
class Report:
    cases: int = 0
    overall: Score = field(default_factory=Score)
    by_kind: dict[str, Score] = field(default_factory=dict)
    by_group: dict[str, Score] = field(default_factory=dict)
    benign_cases: int = 0
    benign_changed: int = 0
    wrong: list[tuple[Case, list[Span]]] = field(default_factory=list)


def load(name: str) -> list[Case]:
    cases = []
    path = CASES / f"{name}.jsonl"
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        row = json.loads(line)
        spans, position = [], 0
        for detail in row["details"]:
            start = row["text"].find(detail["value"], position)
            if start < 0:
                raise ValueError(
                    f"{path.name} line {number}: {detail['value']!r} is not in the text"
                )
            position = start + len(detail["value"])
            spans.append((start, position, detail["kind"]))
        cases.append(Case(row["group"], row["text"], tuple(spans)))
    return cases


def score(expected: list[Span] | tuple[Span, ...], found: list[Span]) -> dict[str, Score]:
    """Per kind. A span found with the wrong kind is a false alarm for that kind and a miss for the
    right one."""
    scores: dict[str, Score] = {}
    wanted, got = Counter(expected), Counter(found)
    for span in wanted | got:
        both = min(wanted[span], got[span])
        kind = scores.setdefault(span[2], Score())
        kind.correct += both
        kind.missed += wanted[span] - both
        kind.false_alarms += got[span] - both
    return scores


def evaluate(cases: list[Case]) -> Report:
    report = Report(cases=len(cases))
    for case in cases:
        found = details(case.text)
        group = report.by_group.setdefault(case.group, Score())
        for kind, result in score(case.expected, found).items():
            report.by_kind.setdefault(kind, Score()).add(result)
            report.overall.add(result)
            group.add(result)
        if not case.expected:
            report.benign_cases += 1
            report.benign_changed += bool(found)
        if sorted(case.expected) != found:
            report.wrong.append((case, found))
    return report


def _percent(value: float | None) -> str:
    return "  n/a" if value is None else f"{value:6.1%}"


def _line(name: str, result: Score) -> str:
    return (
        f"  {name:<9} precision {_percent(result.precision)}  recall {_percent(result.recall)}"
        f"  ({result.correct} correct, {result.false_alarms} false alarms, {result.missed} missed)"
    )


def show(name: str, report: Report, *, wrong: bool) -> None:
    print(f"== {name}: {report.cases} synthetic cases, {report.benign_cases} of them benign")
    print(_line("all", report.overall))
    for kind in sorted(report.by_kind):
        print(_line(kind, report.by_kind[kind]))
    print("  by group:")
    for group in sorted(report.by_group):
        print(_line(group, report.by_group[group]))
    print(f"  benign cases changed: {report.benign_changed} of {report.benign_cases}")
    if wrong:
        for case, found in report.wrong:
            got = [f"{kind} {case.text[start:end]!r}" for start, end, kind in found]
            want = [f"{kind} {case.text[start:end]!r}" for start, end, kind in case.expected]
            print(f"    [{case.group}] {case.text}")
            print(f"      wanted {want or 'nothing'}, got {got or 'nothing'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", choices=SETS, action="append", help="default: both")
    parser.add_argument("--show", action="store_true", help="list the cases it gets wrong")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    for name in args.set or SETS:
        show(name, evaluate(load(name)), wrong=args.show)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
