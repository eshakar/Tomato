"""The labelled Hindi and mixed-script cases, and how they are scored. Every detail is made up."""

import pytest

from devtools.redaction_eval import SETS, Score, evaluate, load, main, score
from shared.redaction import Redactor, details


def test_scoring_is_strict() -> None:
    wanted = [(0, 10, "PHONE"), (20, 32, "AADHAAR")]
    found = [(0, 10, "PHONE"), (22, 32, "AADHAAR"), (40, 50, "EMAIL")]
    result = score(wanted, found)
    assert (result["PHONE"].correct, result["PHONE"].false_alarms, result["PHONE"].missed) == (
        1,
        0,
        0,
    )
    # a partial replacement still leaks digits: a miss and a false alarm
    assert (
        result["AADHAAR"].correct,
        result["AADHAAR"].false_alarms,
        result["AADHAAR"].missed,
    ) == (0, 1, 1)
    assert result["EMAIL"].precision == 0 and result["EMAIL"].recall is None
    assert Score().precision is None


def test_a_wrong_kind_counts_against_both_kinds() -> None:
    result = score([(0, 12, "AADHAAR")], [(0, 12, "PHONE")])
    assert result["AADHAAR"].missed == 1 and result["PHONE"].false_alarms == 1


@pytest.mark.parametrize("name", SETS)
def test_every_case_is_found_and_benign_numbers_stay(name: str) -> None:
    report = evaluate(load(name))
    wrong = [(case.text, found) for case, found in report.wrong]
    assert wrong == []
    assert report.overall.precision == report.overall.recall == 1
    assert report.benign_changed == 0
    assert {"mixed", "context", "spaced", "benign"} <= set(report.by_group)


def test_the_held_out_set_covers_each_group() -> None:
    cases = load("heldout")
    groups = {
        group: sum(case.group == group for case in cases)
        for group in ("mixed", "context", "spaced", "benign")
    }
    assert min(groups.values()) >= 10
    assert sum(len(case.expected) for case in cases) >= 30


def test_details_and_plain_agree() -> None:
    text = "फोन 98 76 54 32 10, आर्डर नं 9786543210"
    assert details(text) == [(4, 18, "PHONE")]
    assert Redactor().plain(text) == "फोन [PHONE_1], आर्डर नं 9786543210"


def test_the_command_prints_both_sets(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "== heldout: 68 synthetic cases, 32 of them benign" in out
    assert "== dev: 40 synthetic cases, 21 of them benign" in out
