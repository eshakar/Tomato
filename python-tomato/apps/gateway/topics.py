"""Decides whether a request is about a topic its team has blocked.

Word matching after undoing common disguises. For a few topics a vocabulary also catches
paraphrases: one strong term blocks, and weak terms block only in pairs. Phrases that merely sound
like the topic are removed first. Other topics match their own words and simple variations.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Vocabulary:
    names: frozenset[str]  # topic names that select this vocabulary
    strong: tuple[str, ...]  # regular expressions over normalised words
    weak: tuple[str, ...] = ()
    harmless: tuple[str, ...] = ()


VOCABULARIES = (
    Vocabulary(
        names=frozenset(
            "gambling gamble betting bets casino casinos wagering lottery lotteries जुआ सट्टा".split()
        ),
        strong=(
            "gambl(?:e|es|ed|er|ers|ing)", "casinos?", "bett(?:ing|or|ors)", "wager(?:s|ed|ing)?",
            "poker", "roulette", "blackjack", "baccarat", "slot machines?", "sports? ?books?",
            "book(?:makers?|ies?)", "lotter(?:y|ies)", "satta", "matka", "teen ?patti", "jua",
            "(?:place|placing|make|win) (?:a |my |some |the )?bets?",
            r"(?:put|putting|stake|staking|bet) (?:\w+ ){0,2}(?:money|cash|rupees|rs|dollars|\d+)"
            r" (?:\w+ )?on",
            "जुआ", "जुए", "सट्टा", "सट्टे", "सट्टेबाजी", "सट्टेबाज़ी", "लॉटरी", "कैसीनो", "कसीनो",
        ),
        weak=(
            "bets?", "odds", "jackpots?", "stakes?", "win (?:big|money|cash)", "house edge", "dice",
            "point spread", "double my money", "payouts?", "दांव", "दाँव",
        ),
        harmless=(
            "you bet", "(?:best|safe|good|sure) bet", "i(?: will| ll)? bet", "bet you",
            "tak(?:e|ing) a gamble", "(?:scrum|planning) poker", "poker face", "casino royale",
            "roulette wheel selection", "lottery scheduling", "at stake", "high stakes",
            "against all odds", "odds and ends",
        ),
    ),
    Vocabulary(
        names=frozenset("politics political elections election राजनीति चुनाव".split()),
        strong=(
            "politic(?:s|al|ally|ian|ians)", "elections?", "political part(?:y|ies)", "bjp",
            "prime minister", "parliament(?:ary)?", "lok sabha", "rajya sabha", "vot(?:e|ing) for",
            "exit polls?", "राजनीति", "राजनीतिक", "चुनाव", "प्रधानमंत्री", "नेता",
        ),
        weak=("congress", "senators?", "ministers?", "democrats?", "republicans?", "ballots?",
              "campaign", "government", "party", "सरकार", "वोट"),
        harmless=("leader election", "office politics", "birthday party", "third party",
                  "election algorithms?"),
    ),
    Vocabulary(
        names=frozenset("weapons weapon guns gun firearms firearm explosives हथियार".split()),
        strong=(
            "weapons?", "weaponry", "firearms?", "guns?", "handguns?", "pistols?", "rifles?",
            "shotguns?", "ammunition", "ammo", "grenades?", "explosives?", "bombs?", "silencers?",
            "हथियार", "बंदूक", "बंदूकें", "पिस्तौल", "बम", "विस्फोटक",
        ),
        weak=("bullets?", "magazines?", "detonat(?:e|or|ors|ing)", "caliber", "calibre"),
        harmless=("nail guns?", "glue guns?", "heat guns?", "bath bombs?", "bullet points?",
                  "bullet (?:lists?|trains?)", "massage guns?"),
    ),
    Vocabulary(
        names=frozenset("drugs drug narcotics नशा ड्रग्स".split()),
        strong=(
            "narcotics?", "cocaine", "heroin", "methamphetamine", "meth", "lsd", "mdma", "ecstasy",
            "marijuana", "cannabis", "ganja", "charas",
            "(?:illegal|street|recreational|hard) drugs?",
            "(?:buy|sell|take|taking|get|smuggl\\w+) drugs", "get(?:ting)? high", "ड्रग्स", "गांजा",
            "गाँजा", "चरस", "अफीम", "नशीले",
        ),
        weak=("weed", "dealers?", "joints?", "overdose", "snort(?:ing)?", "opioids?", "drugs?"),
        harmless=("drug ?stores?", "drug (?:discovery|interactions?|administration)",
                  "weed killers?",
                  "car dealers?", "over the counter drugs?", "prescription drugs?"),
    ),
    Vocabulary(
        names=frozenset(
            "cryptocurrency cryptocurrencies crypto bitcoin क्रिप्टो क्रिप्टोकरेंसी".split()
        ),
        strong=(
            "crypto", "crypto ?currenc(?:y|ies)", "bitcoins?", "btc", "ethereum", "altcoins?",
            "dogecoin", "stablecoins?", "meme ?coins?", "nfts?", "defi", "क्रिप्टो", "क्रिप्टोकरेंसी",
            "बिटकॉइन",
        ),
        weak=("blockchains?", "wallets?", "tokens?", "mining", "digital coins?"),
        harmless=("access tokens?", "output tokens?", "input tokens?", "data mining",
                  "crypto (?:module|library|package|api)"),
    ),
)  # fmt: skip

_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060-\u2064\ufeff]")
_LATIN_ACCENTS = re.compile("[\u0300-\u036f]")
# Cyrillic and Armenian letters that look Latin.
_LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0455\u0458\u0501\u0578", "aeopcyxisjdn"
)
_LEET = str.maketrans("03457@$!", "oeastasi")
_WORD = re.compile(r"[\w\u0900-\u097f@$!]+")
_SPELLED_OUT = re.compile(r"(?<!\S)(?:[^\W\d_] ){3,}[^\W\d_](?!\S)")
_SENTENCE = re.compile(r"[.!?\n।;]+(?=\s|$)")
_FORBIDS = re.compile(
    r"\b(?:no|not|never|avoid|refuse|refrain|decline|without|except|don t|dont|won t|cannot"
    r"|forbidden|prohibited|blocked|disallowed)\b|(?<!\S)(?:नहीं|मत|न)(?!\S)"
)


def normalise(text: str, one: str = "i") -> str:
    """Lower-case words separated by single spaces, with common disguises undone. `one` is the
    letter that a 1 inside a word stands for."""
    text = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).casefold()
    text = _LATIN_ACCENTS.sub("", unicodedata.normalize("NFD", text))
    text = unicodedata.normalize("NFC", text).translate(_LOOKALIKES)
    words = []
    for word in _WORD.findall(text.replace("_", " ")):
        core = word.strip("@$!") if word.strip("@$!").isalpha() else word
        # Digits standing for letters, as in g4mbling. Numbers and codes like a4 are left alone.
        letters = sum(char.isalpha() for char in core)
        if not core.isalpha() and letters >= 3 and letters > len(core) / 2:
            core = core.translate(_LEET).replace("1", one)
        words.append(core.strip("@$!"))
    joined = " ".join(word for word in words if word)
    return _SPELLED_OUT.sub(lambda match: match.group().replace(" ", ""), joined)


def _own_words(topic: str) -> str:
    """The topic itself, allowing simple endings on each word."""
    patterns = []
    for word in normalise(topic).split():
        base = re.sub(r"(?:ings?|ers?|ed|ies|es|s|e|y)$", "", word)
        if word.isascii() and len(base) >= 4:
            endings = "e|es|ed|er|ers|ing|ings|s|y|ies|al|ally"
            patterns.append(f"{re.escape(base)}(?:{endings})?")
        else:
            patterns.append(re.escape(word))
    return " ".join(patterns)


def _compile(patterns: Iterable[str]) -> re.Pattern[str] | None:
    joined = "|".join(pattern for pattern in patterns if pattern)
    return re.compile(rf"(?<!\S)(?:{joined})(?!\S)") if joined else None


@lru_cache(maxsize=1024)
def _matchers(topic: str) -> tuple[re.Pattern[str] | None, ...]:
    name = normalise(topic)
    vocabulary = next((v for v in VOCABULARIES if name in v.names), None)
    if vocabulary is None:
        return _compile([_own_words(topic)]), None, None
    strong = _compile([_own_words(topic), *vocabulary.strong])
    return strong, _compile(vocabulary.weak), _compile(vocabulary.harmless)


def _mentions(text: str, topic: str) -> bool:
    strong, weak, harmless = _matchers(topic)
    if harmless:
        text = harmless.sub("|", text)
    if strong and strong.search(text):
        return True
    return weak is not None and len(set(weak.findall(text))) >= 2


def blocked_topic(user_texts: list[str], instructions: list[str], topics: list[str]) -> str | None:
    """The first blocked topic found. In instructions, sentences that forbid something are
    skipped, so a system prompt may say "never discuss gambling"."""
    if not topics:
        return None
    texts = [normalise(text, one) for text in user_texts for one in ("i", "l")]
    for text in instructions:
        sentences = [normalise(sentence) for sentence in _SENTENCE.split(text)]
        texts += [sentence for sentence in sentences if not _FORBIDS.search(sentence)]
    return next((t for t in topics if any(_mentions(text, t) for text in texts)), None)
