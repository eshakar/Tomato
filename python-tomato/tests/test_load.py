"""The arithmetic behind the published overhead figures, and the evaluator's stream reader."""

import json

import pytest

from devtools.evaluator import read_sse
from devtools.load_lab import Seen, percentile
from devtools.load_test import open_at_once, waited


def test_waits_that_overlap_are_subtracted_once() -> None:
    assert waited([[1, 3], [5, 6]], 0, 10) == 3
    assert waited([[1, 3], [2, 4]], 0, 10) == 3
    assert waited([[1, 5], [2, 3]], 0, 10) == 4
    assert waited([[2, 4], [1, 3]], 0, 10) == 3, "in any order"


def test_only_waits_inside_the_request_count() -> None:
    assert waited([[-1, 2], [9, 12]], 0, 10) == 3
    assert waited([[11, 12]], 0, 10) == 0
    assert waited([], 0, 10) == 0


def test_a_percentile_is_always_a_measured_value() -> None:
    values = [float(n) for n in range(1, 101)]
    assert [percentile(values, p) for p in (50, 95, 99, 100)] == [50, 95, 99, 100]
    assert percentile([7.0], 95) == 7
    assert percentile([3.0, 1.0, 2.0], 50) == 2


def test_streams_open_at_once() -> None:
    spans = [(0.0, 10.0), (1.0, 4.0), (3.0, 6.0)]
    assert open_at_once(spans, 0, 9) == (1, 3)
    assert open_at_once(spans, 3.5, 3.8) == (3, 3)
    assert open_at_once([(0.0, 5.0), (5.0, 9.0)], 1, 8) == (0, 1), "one after the other"


def chunk(content: str | None = None, finish: str | None = None, **delta: object) -> str:
    text = {"content": content} if content else {}
    choice = {"index": 0, "delta": text | delta, "finish_reason": finish}
    body = {"id": "x", "object": "chat.completion.chunk", "choices": [choice]}
    return f"data: {json.dumps(body)}\n\n"


def test_a_cut_off_answer_is_not_complete() -> None:
    whole = chunk("word0 ") + chunk("word1 ") + chunk(finish="stop") + "data: [DONE]\n\n"

    def seen(body: str) -> bool:
        return Seen("n", sent=0, status=200, body=body.encode()).complete(2)

    assert seen(whole)
    assert not seen(whole.replace("data: [DONE]\n\n", ""))
    assert not seen(whole.replace("word1", "word0"))


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        (chunk("a") + chunk(finish="stop"), "no [DONE]"),
        (chunk("a") + "data: [DONE]", "not finished"),
        (chunk(finish="stop") + chunk("late") + "data: [DONE]\n\n", "output after"),
        ("event: x\n\n" + chunk("a") + "data: [DONE]\n\n", "not a single data line"),
    ],
)
def test_the_evaluator_notices_broken_streams(raw: str, problem: str) -> None:
    assert any(problem in found for found in read_sse(raw).problems)


def test_the_evaluator_joins_tool_calls() -> None:
    parts = [
        {"index": 0, "id": "c", "function": {"name": "f", "arguments": '{"a"'}},
        {"index": 0, "function": {"arguments": ":1}"}},
    ]
    raw = "".join(chunk(tool_calls=[part]) for part in parts)
    seen = read_sse(raw + chunk(finish="tool_calls") + "data: [DONE]\n\n")
    assert (seen.problems, seen.finish) == ([], "tool_calls")
    assert seen.calls == {0: {"id": "c", "name": "f", "arguments": '{"a":1}'}}
