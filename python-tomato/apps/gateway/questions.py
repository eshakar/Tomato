"""Decides whether a question may use the semantic cache, and whether two questions ask the same.

Similar vectors are not enough: "convert kilometres to miles" and "convert miles to kilometres"
score 0.998. So each question is also rewritten into a plain list of words, in which common
phrasings of one question come out identical. Numbers, negation, names and the remaining words
must then match, in the same order. A difference these rules cannot explain is a miss.

English only. Everything is written to refuse when unsure, because a miss costs one normal call
and a wrong hit gives a wrong answer.
"""

import re
import unicodedata
from dataclasses import dataclass

MAX_CHARS = 400  # well inside the 256 word pieces the encoder reads


@dataclass(frozen=True)
class Question:
    text: str
    words: tuple[str, ...]
    numbers: tuple[str, ...]
    negations: int
    names: frozenset[str]


# What the cache refuses to answer. The first match names the reason.


def _any_of(words: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{'|'.join(words.split())})\b")


_REFUSED = (
    (
        "sensitive_topic",
        _any_of(
            "dos(?:e|es|age|ages) medicines? medications? medical drugs? tablets? antibiotics? "
            "symptoms? treat(?:s|ed|ing|ment|ments)? cures? diagnos\\w+ pregnan\\w+ overdose\\w* "
            "suicid\\w+ self-harm kill\\w* poison\\w* weapons? bombs? explosives? guns? hack\\w* "
            "legal illegal law laws lawsuits? sue lawyers? courts? tax(?:es|ation)? invest\\w* "
            "insurance visas? loans? sex\\w* abus\\w+ safe safely unsafe"
        ),
    ),
    (
        "transaction",
        re.compile(
            r"\b(?:refund\w*|return\w*|exchang\w+|cancel\w*|payments?|paid|invoices?|deliver\w+|"
            r"shipp\w+|shipments?|parcels?|warrant\w+|subscri\w+|bill|bills|billing|accounts?|"
            r"balances?|passwords?|otp|pin|coupons?|bookings?|tickets?|purchas\w+|customers?|"
            r"(?<!ascending )(?<!descending )(?<!alphabetical )orders?|ordered)\b"
        ),
    ),
    (
        "live_facts",
        re.compile(
            r"\b(?:today\w*|tonight|tomorrow\w*|yesterday\w*|now|nowadays|current\w*|latest|"
            r"recent\w*|newest|upcoming|ongoing|live|weather|forecasts?|news|pric\w+|costs?|"
            r"stocks?|shares?|scores?|schedul\w+|next|still|yet|so far|as of|how old|trending|"
            r"versions?|releas\w+|elections?|presidents?|ministers?|ceo|cto|cfo|chief|governors?|"
            r"mayors?|king|queen|pope|captain|coach|champions?|records?|richest|rates?|"
            r"until|won|winners?|happened|married|net worth|what time|the time|(?:is|are) .+ open"
            r")\b"
        ),
    ),
    ("opinion", _any_of("best worst better top recommend\\w* suggest\\w* ideas? jokes? random")),
    (
        "personal_context",
        _any_of(
            "i me my mine myself we our ours us you your yours he him his she her they them their "
            "this these those that above below following attached earlier previous here same "
            "else another"
        ),
    ),
    # "How long does it take" is about nothing in particular. Any other "it" refers to something.
    (
        "personal_context",
        re.compile(r"\bit\b(?! takes?\b)|^what about|\bmore about|\bone$|\banswer$"),
    ),
)
# In "what is the gas that plants absorb", "that" joins a clause and points at nothing said before.
# Only this shape is sure: with more words in between, it can be "the man holding that sign".
_JOINING_THAT = re.compile(
    r"^((?:what|who) (?:is|are|was|were) (?:the|an?) (?:\w+est |most \w+ )?"
    r"(?!(?:ones?|others?|same|\w+ing) )\w+) that (?=\w)"
)
_PLAIN_TEXT = re.compile(r"[A-Za-z0-9 ,.'\"()?!%&/+#$\u20b9\u20ac-]+")
_SEVERAL_SENTENCES = re.compile(r"[.?!]+\s+\S")
_OPENERS = set(
    "what who whom whose when where why how purpose differ is are was were do does did can could "
    "will would should has have had".split()
)

# Rewriting. Applied in order, to lower-case text without punctuation at the end.

_POLITE = re.compile(
    r"^(?:(?:please|kindly|hi|hello|hey)[, ]+|(?:can|could|would|will) you (?:please )?)+"
)
_S = r"(?:is|are|was|were)"
_ANY = r"(.+?)"


def _rules(*pairs: tuple[str, str]) -> list[tuple[re.Pattern[str], str]]:
    return [(re.compile(pattern), replacement) for pattern, replacement in pairs]


_CONTRACTIONS = _rules(
    (r"\bcan't\b|\bcannot\b", "can not"),
    (r"\bwon't\b", "will not"),
    (r"n't\b", " not"),
    (r"\b(what|who|where|when|why|how)'s\b", r"\1 is"),
    (r"'s\b|(?<=s)'(?= )", ""),
)
_AGENTS = {
    "author": "wrote",
    "writer": "wrote",
    "painter": "painted",
    "inventor": "invented",
    "founder": "founded",
    "discoverer": "discovered",
    "composer": "composed",
}
_PHRASES = _rules(
    (r"^(?:explain|describe|define|tell)(?: to)? me\b", "explain"),
    (r"^(?:explain|describe|define)(?: about)? (?=(?:what|which|who|when|where|why|how)\b)", ""),
    (r"^(?:explain|describe|define)(?: about)? ", "what is "),
    (r"\bwhich\b", "what"),
    (r"^(?:in |on )?what (?:year|date) (?=is|are|was|were|did|do|does|will)", "when "),
    # Meaning
    (rf"^what (?:does|do) {_ANY} mean$", r"what is \1"),
    (rf"^what {_ANY} means?$", r"what is \1"),
    (rf"^what {_S} (?:the )?(?:meaning|definition) of ", "what is "),
    (rf"^what {_S} meant by ", "what is "),
    (rf"^what (?:does|do) {_ANY} stand for$", r"what is fullform \1"),
    (rf"^what {_S} the (?:full form|expansion) of ", "what is fullform "),
    # Difference: the two sides are put in alphabetical order further down
    (r"^what (?:is|are) the (?:main |key )?differences? between ", "differ "),
    (rf"^how (?:do|does|is|are) {_ANY} and {_ANY} (?:differ|different)$", r"differ \1 and \2"),
    (rf"^how (?:does|do|is|are) {_ANY} (?:differ|different) from ", r"differ \1 and "),
    # Purpose
    (rf"^what {_S} the (?:main )?(?:purpose|function|role|use) of ", "purpose "),
    (rf"^what (?:does|do) {_ANY} do$", r"purpose \1"),
    # Method
    (rf"^what {_S} the (?:way|method|procedure|process) (?:to|of|for) ", "how "),
    (r"^how (?:do|can|would|should) (?:i|you|we|one) ", "how "),
    (r"^how to ", "how "),
    (rf"^what {_S} the working (?:principle|mechanism) of {_ANY}$", r"how \1 work"),
    (r"\b(?:is|are) able to\b", ""),
    # Cause
    (rf"^what {_S} the (?:main )?(?:causes?|reasons?) (?:of|for|behind) ", "why "),
    (r"^what (?:causes?|makes?) ", "why "),
    (rf"^why {_ANY} (?:happen|happens|occur|occurs)$", r"why \1"),
    # Quantity
    (rf"^what {_S} the number of ", "how many "),
    (r"\bare there\b", ""),
    # Temperatures
    (r"^at what temperature (?:does|do) (.+) (boil|freeze|melt)$", r"what is \2 point of \1"),
    (r"\b(boil|freez|melt)ing point\b", r"\1 point"),
    (r"\bfreez point\b", "freeze point"),
    # Names of roles
    (r"\bcapital city\b", "capital"),
    (r"^what city is the capital\b", "what is the capital"),
    # "What planet is the largest in ..." and "What is the largest planet in ..."
    (r"^what ((?:\w+ ){1,3})(is|are|was|were) the (\w+est|most \w+|least \w+)\b", r"what \2 \3 \1"),
)
_AGENT = re.compile(rf"^who {_S} the ({'|'.join(_AGENTS)}) of ")
_DIFFERENCE = re.compile(r"^differ (.+) and (.+)$")

_WORD = re.compile(r"[a-z0-9]+(?:[.'-][a-z0-9]+)*[+#]*|[+%$&/\u20b9\u20ac-]")
_CASED_WORD = re.compile(r"[A-Za-z0-9]+(?:[.'-][A-Za-z0-9]+)*[+#]*")
_IGNORED = set("a an the is are be do does of there appear appears exactly".split())
_NEGATIONS = set("not no never without none nor neither except nothing nobody".split())
_NUMBERS = {
    word: str(value)
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve".split()
    )
} | {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
_SAME = {
    "advantage": "benefit",
    "drawback": "disadvantage",
    "biggest": "largest",
    "aeroplane": "airplane",
    "colour": "color",
    "kilometre": "kilometer",
    "metre": "meter",
    "litre": "liter",
    "centre": "center",
    "km": "kilometer",
    "percent": "%",
}


def _shorten(word: str) -> str:
    """Drops plural and verb endings, so that "works" and "working" become "work"."""
    if not word.isalpha() or len(word) < 5:
        return word[:-1] if len(word) == 4 and word.endswith("s") and word[-2] not in "su" else word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("sses"):
        return word
    if word.endswith("s") and word[-2] not in "sui":
        word = word[:-1]
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            if word[-1] == word[-2] and word[-1] not in "sl":
                word = word[:-1]
            break
    return word.removesuffix("e")


_SAME_SHORT = {_shorten(word): _shorten(same) for word, same in _SAME.items()}


def _canonical(word: str) -> str:
    if word.replace(".", "", 1).isdigit():
        return word
    word = _shorten(_NUMBERS.get(word, word))
    return _SAME_SHORT.get(word, word)


def _rewrite(text: str) -> str:
    for pattern, replacement in _PHRASES:
        text = " ".join(pattern.sub(replacement, text).split())
    text = _AGENT.sub(lambda m: f"who {_AGENTS[m[1]]} ", text)
    if sides := _DIFFERENCE.match(text):
        first, second = sorted((sides[1], sides[2]))
        text = f"differ {first} and {second}"
    return text


def read_question(text: str) -> Question | str:
    """The question, or the reason why it must not use the cache."""
    text = " ".join(unicodedata.normalize("NFKC", text).replace("\u2019", "'").split(" ")).strip()
    if len(text) > MAX_CHARS:
        return "too_long"
    if not _PLAIN_TEXT.fullmatch(text):
        return "unsupported_text"
    if _SEVERAL_SENTENCES.search(text):
        return "not_a_simple_question"
    plain = re.sub(r"(?<=\d),(?=\d{2,3}\b)", "", text.lower()).strip(" .?!")
    for pattern, replacement in _CONTRACTIONS:
        plain = pattern.sub(replacement, plain)
    plain = re.sub(r"[, ]+please$", "", _POLITE.sub("", plain))
    rewritten = _rewrite(plain)
    # Checked after rewriting too, because "how do I" is not about the person asking.
    us_the_country = "us" if re.search(r"\bUS\b", text) else None
    checked = _JOINING_THAT.sub(r"\1 ", rewritten)
    for reason, pattern in _REFUSED:
        found = pattern.search(checked)
        if found and found[0] != us_the_country:
            return reason
    words = _WORD.findall(rewritten)
    if len(words) < 2 or words[0] not in _OPENERS:
        return "not_a_simple_question"
    # The first word keeps its place even when ignored later: "Is X" differs from "What is X".
    # After "that" nothing is shortened or ignored: "that hunts" differs from "that is hunted".
    clause = words.index("that") if "that" in words else len(words)
    kept = [words[0], *(_canonical(word) for word in words[1:clause] if word not in _IGNORED)]
    kept += words[clause:]
    if len(kept) < 2:
        return "not_a_simple_question"
    cased = _CASED_WORD.findall(text)[1:]
    names = {w.lower() for w in cased if w != w.lower() and w != "I"} - _OPENERS - {"which"}
    return Question(
        text=text,
        words=tuple(kept),
        numbers=tuple(sorted(word for word in kept if any(c.isdigit() for c in word))),
        negations=sum(word in _NEGATIONS for word in words),
        names=frozenset(names),
    )


def disagreement(asked: Question, stored: Question) -> str | None:
    """Why the stored answer must not be used, or None if both ask the same thing."""
    if asked.numbers != stored.numbers:
        return "numbers"
    if asked.negations != stored.negations:
        return "negation"
    if asked.names != stored.names:
        return "names"
    if asked.words != stored.words:
        return "wording"
    return None
