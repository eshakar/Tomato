"""Finds and replaces emails, phone numbers, Aadhaar numbers and PANs in text and JSON.

Pattern matching, not understanding: docs/architecture.md lists what it misses. Order numbers look
like phone numbers, so digits labelled as an order, invoice and so on are left alone unless they
are written in an unmistakable phone or Aadhaar format.
"""

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from typing import Any

CONTEXT = 48  # characters before a number that may say what it is
MAX_JSON_DEPTH = 6  # JSON inside JSON strings inside JSON
_TAKEN = "\0"  # covers text that has already been recognised
_ZW = "\u200b"  # stands for any invisible character after _fold

# A number starts after anything but a letter or digit. An escaped newline also counts, because
# prose sometimes quotes JSON.
_START = r"(?:(?<![^\W_])|(?<=\\[nrt]))"
_ALONE = _START + r"(?<!\d\.)"
_END = r"(?![^\W_])(?!\.\d)"
_GROUPED_START = _ALONE + r"(?<!\d-)"
_GROUPED_END = _END + r"(?!-\d)"
_S = rf"[ .\-{_ZW}]{{1,2}}"
_S0 = rf"[ .\-{_ZW}]{{0,2}}"
_PREFIX_GAP = rf"[ \-{_ZW}]{{0,2}}"  # no dot: 0.9876543210 is a number
_UUID = re.compile(r"(?<![^\W_])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![^\W_])")

_EMAIL = re.compile(
    rf"(?<![\w.%+'\u0900-\u097f-])[\w.%+'\u0900-\u097f{_ZW}-]{{1,256}}(?:@|%40){_ZW}?"
    rf"(?:[\w\u0900-\u097f{_ZW}-]{{1,63}}\.){{1,8}}[^\W\d_][^\W\d_\u0900-\u097f]*"
    r"[\w\u0900-\u097f-]{1,62}",
    re.IGNORECASE,
)
_PAN = re.compile(
    rf"{_START}(?!(?i:order))(?:[A-Za-z]{{5}}\d{{4}}[A-Za-z]|"
    rf"[A-Z]{{5}}[ -]\d{{4}}[ -]?[A-Z]){_END}"
)
_INTERNATIONAL = re.compile(
    r"(?<![\w+])(?:"
    rf"(?:\+|00)[ {_ZW}]?\(?91\)?(?:[ .\-(){_ZW}]{{0,3}}\d){{10}}"
    rf"|(?:\+|00)[ {_ZW}]?\(?1\)?(?:[ .\-(){_ZW}]{{0,3}}\d){{10}}"
    rf"|\+[ {_ZW}]?\(?[2-9](?:[ .\-(){_ZW}]{{0,3}}\d){{7,14}}"
    rf"|00[2-9](?:[ .\-(){_ZW}]{{0,3}}\d){{9,13}}"
    r")(?!\d)"
)
_AADHAAR_GROUPED = re.compile(rf"{_GROUPED_START}\d{{4}}{_S}\d{{4}}{_S}\d{{4}}(?![^\W_])")
_CARD = re.compile(r"(?<![\d])(?<!\d[ -])\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?![ -]?\d)")
_TWELVE = re.compile(rf"{_ALONE}\d{{12}}{_END}")
_PHONE_PLAIN = re.compile(rf"{_ALONE}(?:0?[6-9]\d{{9}}|0[1-9]\d{{8,9}}){_END}")
_PHONE_GROUPED = re.compile(
    rf"{_GROUPED_START}(?:"
    rf"(?:(?:91|0){_PREFIX_GAP})?(?:[6-9]\d{{9}}|[6-9]\d{{4}}{_S}\d{{5}}|[6-9]\d{{2}}{_S}\d{{3}}{_S}\d{{4}}"
    rf"|[6-9]\d{{3}}{_S}\d{{3}}{_S}\d{{3}}|[6-9]\d{{3}}{_S}\d{{6}}|[6-9]\d{{3}}{_S}\d{{2}}{_S}\d{{4}}|[6-9]\d{{2}}{_S}\d{{4}}{_S}\d{{3}}"
    rf"|[6-9]\d{_S}\d{{4}}{_S}\d{{4}}|[6-9]\d{{2}}{_S}\d{{7}}|[6-9]\d{{5}}{_S}\d{{4}})"
    rf"|\(?0[1-9]\d{{1,3}}\)?{_S}\d{{3,8}}(?:{_S}\d{{3,4}})?"
    rf"|(?:\([2-9]\d{{2}}\){_S0}|[2-9]\d{{2}}{_S})\d{{3}}{_S}\d{{4}}"
    rf"){_GROUPED_END}"
)
# Ten digits spaced any way, as in "98 76 54 32 10" or "98765 - 43210". Only after a word that says
# it is a phone, because lists of scores or amounts can look the same.
_PHONE_SPACED = re.compile(rf"{_GROUPED_START}[6-9](?:[ .\-{_ZW}]{{0,3}}\d){{9}}{_GROUPED_END}")

_ID_WORDS = (
    r"orders?|ord|invoices?|inv|tickets?|tracking|awb|shipments?|consignments?|transactions?|txns?"
    r"|utr|references?|ref|receipts?|sku|items?|products?|bookings?|pnr|cases?|serial"
    r"|models?|ऑर्डर|आर्डर|ऑडर|इनवॉइस|बिल|टिकट|बुकिंग|रसीद|ट्रैकिंग|शिपमेंट|लेनदेन|पीएनआर"
    r"|ग्राहक|संदर्भ|मॉडल"
)
_ID_CONTEXT = re.compile(
    rf"(?<![^\W_])(?:{_ID_WORDS})"
    r"(?:[\s_\-#:/.\"'=\\(]|ids?|no|nos|num|numbers?|codes?|is|was|आईडी|नंबर|नम्बर|नं|संख्या|क्रमांक|है)*$",
    re.IGNORECASE,
)
_ID_PREFIX = re.compile(r"(?<![^\W_])(?!(?:PH|TEL|MOB|CALL|CELL|FAX|WA|NO)[-_/#])[A-Z]{2,5}[-_/#]$")
_PHONE_CONTEXT = re.compile(
    r"phone|mobile|mob\b|call|whatsapp|contact|\btel|cell|फोन|फ़ोन|मोबाइल|कॉल|संपर्क|व्हाट्सएप"
    r"|नंबर|नम्बर|नं(?![\u0900-\u097f])",
    re.IGNORECASE,
)
_AADHAAR_CONTEXT = re.compile(r"aa?dh?aa?r|uidai|\buid\b|आधार", re.IGNORECASE)
_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d[\d.eE+-]*')

_D = (
    "0123456789", "1234067895", "2340178956", "3401289567", "4012395678",
    "5987604321", "6598710432", "7659821043", "8765932104", "9876543210",
)  # fmt: skip
_P = (
    "0123456789", "1576283094", "5803796142", "8916043527",
    "9453126870", "4286573901", "2793806415", "7046913258",
)  # fmt: skip


def verhoeff_valid(digits: str) -> bool:
    """The checksum every real Aadhaar number passes. One random number in ten also does."""
    check = 0
    for i, digit in enumerate(reversed(digits)):
        check = int(_D[check][int(_P[i % 8][int(digit)])])
    return check == 0


def _luhn_valid(text: str) -> bool:
    digits = [int(char) for char in reversed(text) if char.isdigit()]
    doubled = [sum(divmod(2 * digit, 10)) for digit in digits[1::2]]
    return (sum(digits[::2]) + sum(doubled)) % 10 == 0


def _fold(text: str) -> str:
    """Same length as the input, with digits of any script, wide letters, dashes, spaces and
    invisible characters reduced to one form each. Positions therefore still match."""
    if text.isascii():
        return text
    table: dict[int, str] = {}
    for char in set(text):
        if char.isascii():
            continue
        category = unicodedata.category(char)
        plain = unicodedata.normalize("NFKC", char)
        if category == "Nd":
            table[ord(char)] = str(unicodedata.decimal(char))
        elif category == "Pd":
            table[ord(char)] = "-"
        elif category == "Zs":
            table[ord(char)] = " "
        elif category == "Cf":
            table[ord(char)] = _ZW
        elif len(plain) == 1 and plain.isascii():
            table[ord(char)] = plain
    return text.translate(table)


def _is_identifier(before: str) -> bool:
    return bool(_ID_CONTEXT.search(before) or _ID_PREFIX.search(before))


def _is_amount_range(found: str) -> bool:
    groups = re.findall(r"\d+", found)
    return len(groups) > 1 and all(group.endswith("00") for group in groups)


def _is_phone(pattern: re.Pattern[str], found: str, near: str) -> bool:
    if _is_identifier(near) or _is_amount_range(found):
        return False
    if pattern is _PHONE_SPACED:
        return bool(_PHONE_CONTEXT.search(near))
    if pattern is _PHONE_GROUPED and found.lstrip("(").startswith("0"):
        return sum(char.isdigit() for char in found) in (10, 11)
    return True


def _twelve_digits(digits: str, near: str) -> str | None:
    if _AADHAAR_CONTEXT.search(near):
        return "AADHAAR"
    if _is_identifier(near):
        return None
    if digits[0] not in "01" and verhoeff_valid(digits):
        return "AADHAAR"
    return "PHONE" if re.match("91[6-9]", digits) else None


def _classify(pattern: re.Pattern[str], found: str, near: str) -> str | None:
    """What a match is. "" means text that must stay as it is, None that it is nothing."""
    if pattern is _UUID:
        return ""
    if pattern is _CARD:  # its first twelve digits are not an Aadhaar number
        return "" if _luhn_valid(found) else None
    if pattern is _TWELVE:
        return _twelve_digits(found, near)
    if pattern in (_PHONE_PLAIN, _PHONE_GROUPED, _PHONE_SPACED):
        return "PHONE" if _is_phone(pattern, found, near) else None
    return {_EMAIL: "EMAIL", _PAN: "PAN", _AADHAAR_GROUPED: "AADHAAR"}.get(pattern, "PHONE")


_WITH_DIGITS = (
    _PAN,
    _INTERNATIONAL,
    _AADHAAR_GROUPED,
    _TWELVE,
    _PHONE_PLAIN,
    _PHONE_GROUPED,
    _PHONE_SPACED,
)


def _find(text: str, before: str) -> list[tuple[int, int, str]]:
    """Spans to replace. The most certain patterns go first, and what they find is hidden from the
    rest. A match that turns out to be nothing does not hide what overlaps it."""
    has_digits = re.search(r"\d", text) is not None
    patterns = [_UUID, _CARD] if has_digits else []
    patterns += [_EMAIL] if "@" in text or "%40" in text else []
    patterns += _WITH_DIGITS if has_digits else ()
    spans: list[tuple[int, int, str]] = []
    left = text
    for pattern in patterns:
        found: list[tuple[int, int, str]] = []
        position = 0
        while match := pattern.search(left, position):
            start, end = match.span()
            near = (before + text[max(0, start - CONTEXT) : start])[-CONTEXT:]
            kind = _classify(pattern, match.group(), near)
            if kind is None:
                position = start + 1
            else:
                found.append((start, end, kind))
                position = end
        pieces, position = [], 0
        for start, end, _ in found:
            pieces += [left[position:start], _TAKEN * (end - start)]
            position = end
        left = "".join([*pieces, left[position:]])
        spans += found
    return [span for span in spans if span[2]]


def details(text: str, before: str = "") -> list[tuple[int, int, str]]:
    """Where text's personal details are, as (start, end, kind) in order. `before` is what came
    just ahead of it, such as its JSON key."""
    return sorted(_find(_fold(text), _fold(before[-CONTEXT:])))


class Redactor:
    """One per request. The same value always gets the same placeholder, such as [PHONE_1], so a
    model can still tell two people apart."""

    def __init__(self, *, numbered: bool = True) -> None:
        self.counts: Counter[str] = Counter()
        self._numbered = numbered
        self._names: dict[tuple[str, str], str] = {}

    def _placeholder(self, kind: str, value: str) -> str:
        self.counts[kind.lower()] += 1
        if not self._numbered:
            return f"[{kind}]"
        plain = re.sub(r"[\W_]", "", value).casefold()
        key = (kind, plain[-10:] if kind == "PHONE" else plain)
        if key not in self._names:
            number = sum(existing == kind for existing, _ in self._names) + 1
            self._names[key] = f"[{kind}_{number}]"
        return self._names[key]

    def plain(self, text: str, before: str = "") -> str:
        """Text only. `before` is what came just ahead of it, such as its JSON key."""
        spans = details(text, before)
        if not spans:
            return text
        folded = _fold(text)
        pieces, position = [], 0
        for start, end, kind in spans:
            pieces += [text[position:start], self._placeholder(kind, folded[start:end])]
            position = end
        return "".join([*pieces, text[position:]])

    def text(self, text: str, before: str = "", depth: int = 0) -> str:
        """Text that may itself be JSON. Valid JSON stays valid, with its layout untouched."""
        if depth < MAX_JSON_DEPTH and text.lstrip()[:1] in ("{", "["):
            try:
                json.loads(text)
            except (ValueError, RecursionError):
                pass
            else:
                return self._json(text, depth)
        return self.plain(text, before)

    def _json(self, text: str, depth: int) -> str:
        def replace(match: re.Match[str]) -> str:
            token = match.group()
            before = text[max(0, match.start() - CONTEXT) : match.start()]
            if token[0] == '"':
                value = json.loads(token)
                clean = self.text(value, before, depth + 1)
                return token if clean == value else json.dumps(clean, ensure_ascii=False)
            clean = self.plain(token, before)
            return token if clean == token else json.dumps(clean)

        return _JSON_TOKEN.sub(replace, text)


def redact_text(text: str) -> str:
    """For logs, where a last check costs little."""
    return Redactor(numbered=False).plain(text)


def walk_strings(value: Any, change: Callable[[str, str], Any], key: str = "") -> Any:
    """Rebuilds plain data, passing every string to `change` with its key."""
    if isinstance(value, str):
        return change(value, key)
    if isinstance(value, list):
        return [walk_strings(item, change, key) for item in value]
    if isinstance(value, dict):
        return {name: walk_strings(item, change, str(name)) for name, item in value.items()}
    return value
