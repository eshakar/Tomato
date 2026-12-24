"""The matching rules, with the real encoder and the labelled pairs in tests/data."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from apps.gateway.encoder import SentenceEncoder, load_encoder
from apps.gateway.encoder_files import DEFAULT_FOLDER
from apps.gateway.questions import Question, disagreement, read_question
from shared.teams import TeamConfig

PAIRS = json.loads((Path(__file__).parent / "data/cache_pairs.json").read_text(encoding="utf-8"))
THRESHOLD = float(TeamConfig().cache_similarity_threshold)


@pytest.fixture(scope="module")
def encoder() -> SentenceEncoder:
    return load_encoder(DEFAULT_FOLDER)


def similarity(encoder: SentenceEncoder, first: str, second: str) -> float:
    pairs = zip(encoder.encode(first), encoder.encode(second), strict=True)
    return sum(a * b for a, b in pairs)


def same(first: str, second: str) -> bool:
    a, b = read_question(first), read_question(second)
    return isinstance(a, Question) and isinstance(b, Question) and disagreement(a, b) is None


def why(first: str, second: str) -> str | None:
    a, b = read_question(first), read_question(second)
    assert isinstance(a, Question) and isinstance(b, Question)
    return disagreement(a, b)


# Recorded in docs/architecture.md. A change here means the measurements must be repeated.
@pytest.mark.parametrize(("part", "expected"), [("tune", 21), ("check", 16)])
def test_measured_hits_on_the_labelled_pairs(
    encoder: SentenceEncoder, part: str, expected: int
) -> None:
    def hits(label: str) -> list[list[str]]:
        pairs = PAIRS[part][label]
        return [p for p in pairs if same(*p) and similarity(encoder, *p) >= THRESHOLD]

    assert hits("different") == [], "a wrong answer would be served"
    assert len(hits("same")) == expected


def test_similarity_alone_would_be_wrong(encoder: SentenceEncoder) -> None:
    """Why the word rules exist: no threshold separates these."""
    reverse = "How do I convert miles to kilometres?", "How do I convert kilometres to miles?"
    paraphrase = "What is the boiling point of water?", "At what temperature does water boil?"
    assert similarity(encoder, *reverse) > 0.99 > 0.85 > similarity(encoder, *paraphrase)


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ("Which foods contain gluten?", "Which foods don't contain gluten?", "negation"),
        ("Can plants grow with sunlight?", "Can plants grow without sunlight?", "negation"),
        ("What is 1.5% of 200?", "What is 15% of 200?", "numbers"),
        ("When did World War One end?", "When did World War II end?", "numbers"),
        ("How do I merge two branches?", "How do I merge three branches?", "numbers"),
        ("What does Polish mean?", "What does polish mean?", "names"),
        ("What is the capital of France?", "What is the capital of Germany?", "names"),
        ("How do I enable dark mode?", "How do I disable dark mode?", "wording"),
        ("Is Pluto larger than Mars?", "Is Mars larger than Pluto?", "wording"),
        ("What do lions eat?", "What eats lions?", "wording"),
        ("What do cats have?", "What are cats?", "wording"),
        ("What was the population of Rome?", "What is the population of Rome?", "wording"),
        ("What is 2+3 in binary?", "What is 2-3 in binary?", "numbers"),
        ("What are the fish that eat sharks?", "What are the fish that sharks eat?", "wording"),
        ("What is the gas that plants absorb?", "What is the gas that plants emit?", "wording"),
        ("What is the animal that hunts?", "What is the animal that is hunted?", "wording"),
        ("What is the firm that owns Fiat?", "What is the firm that owned Fiat?", "wording"),
        ("What is a bird that can fly?", "What is a bird that can not fly?", "negation"),
    ],
)
def test_near_misses_are_refused_with_a_reason(first: str, second: str, reason: str) -> None:
    assert why(first, second) == why(second, first) == reason


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("What's inflation?", "Please explain inflation"),
        ("What is 1,000 divided by 5?", "What is 1000 divided by five?"),
        ("How is a frog different from a toad?", "What is the difference between toads and frogs?"),
        ("What causes rust?", "Why does rust happen?"),
        # "that" joins a clause here, it does not point at something said earlier
        ("What is the gas that plants absorb?", "What's the gas that plants absorb?"),
        ("Who is the person that invented radio?", "Who's the person that invented radio?"),
        (
            "What is the biggest animal that lives on land?",
            "What is the largest animal that lives on land?",
        ),
    ],
)
def test_common_phrasings_of_one_question_match(first: str, second: str) -> None:
    assert same(first, second)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("What is my balance?", "transaction"),
        ("What is the refund policy?", "transaction"),
        ("Where is order 1234?", "transaction"),
        ("What's the weather in Pune?", "live_facts"),
        ("Who is the prime minister of India?", "live_facts"),
        ("What time is it in Delhi?", "live_facts"),
        ("What is the gold rate?", "live_facts"),
        ("What dose of paracetamol is right?", "sensitive_topic"),
        ("Is it legal to record a call?", "sensitive_topic"),
        ("Which phone is the best?", "opinion"),
        ("Why does my computer overheat?", "personal_context"),
        ("What about France?", "personal_context"),
        ("What does this mean?", "personal_context"),
        ("What does that mean?", "personal_context"),
        ("What is that?", "personal_context"),
        ("What is that gas?", "personal_context"),
        ("What is the colour of that gas?", "personal_context"),
        ("What is the reason for that?", "personal_context"),
        ("What is the man holding that sign doing?", "personal_context"),
        ("What is the west ignoring that treaty for?", "personal_context"),
        ("Why is the sky that colour?", "personal_context"),
        ("What is the one that plants absorb?", "personal_context"),
        ("What is the gas that does that?", "personal_context"),
        ("What is the gas that my plants absorb?", "personal_context"),
        ("What is the gas that they absorb?", "personal_context"),
        ("Reply with OK", "not_a_simple_question"),
        ("Write a poem about rain", "not_a_simple_question"),
        ("Water boils. Why is that so?", "not_a_simple_question"),
        ("What is SQL?\nAnswer in JSON", "unsupported_text"),
        ("बारिश क्यों होती है?", "unsupported_text"),
        ("What is " + "very " * 100 + "long?", "too_long"),
    ],
)
def test_other_questions_never_use_the_cache(text: str, reason: str) -> None:
    assert read_question(text) == reason


def test_the_threshold_default_is_the_measured_one() -> None:
    assert TeamConfig().cache_similarity_threshold == Decimal("0.85")


def test_markers_in_a_question_are_plain_text(encoder: SentenceEncoder) -> None:
    assert encoder.encode("What is [SEP]?") != encoder.encode("What is ?")
