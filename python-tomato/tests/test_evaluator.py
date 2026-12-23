"""The black-box evaluator's own rules, which must hold for real providers as well as fixtures."""

import pytest

from devtools.evaluator import fell_back


@pytest.mark.parametrize(
    ("attempts", "expected"),
    [
        ([("gemini", "chaos"), ("groq", "ok")], True),  # made to fail, then the other answered
        ([("groq", "ok")], True),  # the other was the first choice: nothing had to fail
        ([("groq", "rate_limited"), ("groq", "ok")], True),  # a real 429, retried
        ([("gemini", "chaos"), ("groq", "timeout"), ("groq", "ok")], True),
        ([("gemini", "ok")], False),  # the provider that was made to fail answered
        ([("gemini", "rate_limited"), ("groq", "ok")], False),  # it was really called
        ([("gemini", "chaos"), ("groq", "rate_limited")], False),  # nobody answered
        ([], False),
    ],
)
def test_what_counts_as_a_fallback(attempts: list[tuple[str, str]], expected: bool) -> None:
    assert fell_back(attempts, "gemini", "groq") is expected
