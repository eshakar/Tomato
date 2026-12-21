"""Redaction, blocked topics and schema checks. Every personal detail here is made up."""

import json
import logging
import sys
import time
from typing import Any

import pytest

from apps.gateway.chat_request import parse_chat_request
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import guard
from apps.gateway.structured import MAX_SCHEMA_DEPTH, OutputContract
from apps.gateway.topics import blocked_topic
from shared.logs import JsonFormatter
from shared.redaction import Redactor, redact_text, verhoeff_valid

AADHAAR = "234567890124"  # made up, with a valid checksum


def test_the_made_up_aadhaar_has_a_valid_checksum() -> None:
    assert verhoeff_valid(AADHAAR)
    assert not verhoeff_valid("234567890123")


# Text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Email
        ("write to raj.kumar+x@mail.example.co.in today", "write to [EMAIL] today"),
        ("<raj@example.com>, RAJ@EXAMPLE.COM.", "<[EMAIL]>, [EMAIL]."),
        ("mail=raj%40example.com", "mail=[EMAIL]"),
        ("ईमेल: राज@उदाहरण.भारत है", "ईमेल: [EMAIL] है"),
        ("raj\u200b@example.com", "[EMAIL]"),
        # Indian phones
        ("call 9876543210 now", "call [PHONE] now"),
        ("+91 98765 43210", "[PHONE]"),
        ("+91-98765-43210,", "[PHONE],"),
        ("+919876543210", "[PHONE]"),
        ("0091 9876543210", "[PHONE]"),
        ("919876543210", "[PHONE]"),
        ("09876543210", "[PHONE]"),
        ("98765-43210", "[PHONE]"),
        ("987 654 3210", "[PHONE]"),
        ("9876 543 210", "[PHONE]"),
        ("phone 9 8 7 6 5 4 3 2 1 0", "phone [PHONE]"),
        ("011-23456789", "[PHONE]"),
        ("022 2345 6789", "[PHONE]"),
        ("मेरा नंबर ९८७६५४३२१० है", "मेरा नंबर [PHONE] है"),
        ("+९१ ९८७६५ ४३२१०", "[PHONE]"),
        ("फ़ोन: ९८७६५-४३२१०।", "फ़ोन: [PHONE]।"),
        ("98765\u201143210", "[PHONE]"),  # non-breaking hyphen
        ("9876543210/9876543211", "[PHONE]/[PHONE]"),
        ("phone_9876543210", "phone_[PHONE]"),
        ("Mob-9876543210", "Mob-[PHONE]"),
        # International phones
        ("+1 (415) 555-2671", "[PHONE]"),
        ("(415) 555-2671", "[PHONE]"),
        ("415-555-2671", "[PHONE]"),
        ("+44 20 7946 0958", "[PHONE]"),
        ("+49 30 123456", "[PHONE]"),
        ("+971 50 123 4567", "[PHONE]"),
        ("+6591234567", "[PHONE]"),
        # Aadhaar
        ("2345 6789 0124", "[AADHAAR]"),
        ("1234-5678-9012", "[AADHAAR]"),
        (AADHAAR, "[AADHAAR]"),
        ("Aadhaar no: 123456789012", "Aadhaar no: [AADHAAR]"),
        ("आधार २३४५ ६७८९ ०१२४", "आधार [AADHAAR]"),
        # PAN
        ("PAN ABCDE1234F.", "PAN [PAN]."),
        ("pan abcpe1234f", "pan [PAN]"),
        ("ABCDE 1234 F", "[PAN]"),
        ("पैन ABCDE१२३४F है", "पैन [PAN] है"),
        # Labels do not hide an unmistakable format
        ("order for +91 98765 43210", "order for [PHONE]"),
        ("order 12 from 9876543210", "order 12 from [PHONE]"),
        ("order 9876543210, phone 9876543211", "order 9876543210, phone [PHONE]"),
    ],
)
def test_personal_details_are_replaced(text: str, expected: str) -> None:
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Order 9876543210 is late",
        "order ID: 9876543210",
        "order #9876543210",
        "Order number is 9876543210",
        "ORD-9876543210",
        "INV/9876543210",
        "invoice no. 7012345678",
        "Tracking 234567890124",
        "171-9876543-1234567",
        "ऑर्डर नंबर 9876543210",
        "ऑर्डर आईडी ९८७६५४३२१०",
        "https://shop.example/orders/9876543210",
        "SKU-60012345",
        "TXN9876543210X",
        "paid 25000 on 2026-12-21 at 10:30:45",
        "2026-12-21T10:30:45.123456+05:30",
        "timestamp 1766300000 and 1766300000123",
        "salary 75000-80000",
        "pi is 3.14159265358979",
        "0.9876543210",
        "4111 1111 1111 1111",
        "192.168.100.200",
        "version 10.2.3-beta.4",
        "scores 9 8 7 6 5 4 3 2 1 0",
        "123e4567-e89b-12d3-a456-426614174000",
        "@channel please look, cost 5 @ 10.50",
        "chapter 1234 a",
        "",
    ],
)
def test_other_numbers_are_left_alone(text: str) -> None:
    assert redact_text(text) == text


@pytest.mark.parametrize("gap", [" ", ", ", "\n", " / "])
def test_neighbouring_details_do_not_hide_each_other(gap: str) -> None:
    details = {
        "+91 98765 43210": "[PHONE]",
        "2345 6789 0124": "[AADHAAR]",
        "9876543210": "[PHONE]",
        "ABCDE1234F": "[PAN]",
        "raj@x.com": "[EMAIL]",
        "98765 43210": "[PHONE]",
        "+1 415 555 2671": "[PHONE]",
        "011-23456789": "[PHONE]",
        "415-555-2671": "[PHONE]",
        "234567890124": "[AADHAAR]",
    }
    for first, first_name in details.items():
        for second, second_name in details.items():
            assert redact_text(first + gap + second) == first_name + gap + second_name


def test_a_bracketed_country_code_is_covered() -> None:
    assert "98765" not in redact_text("(+91) 98765 43210")


def test_placeholders_tell_people_apart() -> None:
    redactor = Redactor()
    text = redactor.text("a@x.com, b@x.com, A@X.com; +91 98765 43210 or 9876543210")
    assert text == "[EMAIL_1], [EMAIL_2], [EMAIL_1]; [PHONE_1] or [PHONE_1]"
    assert redactor.counts == {"email": 3, "phone": 2}
    assert redactor.text(text) == text, "redacting twice changes nothing"


def test_json_text_stays_json_with_its_layout() -> None:
    raw = (
        '{\n  "order_id": 9876543210,\n  "phone": 9876543210, "mail": "raj\\u0040x.com",'
        '\n  "raj@x.com": 1.50, "big": 1e400, "inner": "{\\"p\\": \\"+919876543210\\"}",'
        ' "list": ["2345 6789 0124", null, true]\n}'
    )
    clean = Redactor().text(raw)
    data = json.loads(clean)
    assert data["order_id"] == 9876543210
    assert data["phone"] == "[PHONE_1]"
    assert data["mail"] == "[EMAIL_1]" and "[EMAIL_1]" in data
    assert json.loads(data["inner"]) == {"p": "[PHONE_1]"}
    assert data["list"] == ["[AADHAAR_1]", None, True]
    assert clean.startswith('{\n  "order_id": 9876543210,\n') and "1.50" in clean

    duplicate = '{"a": "raj@x.com", "a": "fine"}'
    assert "raj" not in Redactor().text(duplicate), "a hidden duplicate key is still sent"
    untouched = '{ "a":1.0,\n"b" : "c" }'
    assert Redactor().text(untouched) == untouched


def test_text_that_quotes_json_is_covered() -> None:
    assert "98765" not in redact_text(r'log: {"note":"call\n9876543210"} end')


@pytest.mark.parametrize(
    "text", ["9" * 200_000, "a" * 200_000 + "@", "a.b" * 60_000 + "@x", "98765 " * 40_000]
)
def test_hostile_text_is_handled_quickly(text: str) -> None:
    started = time.monotonic()
    redact_text(text)
    assert time.monotonic() - started < 3


def test_logs_are_redacted_as_a_last_resort() -> None:
    record = logging.LogRecord(
        "t", 20, __file__, 1, "from %s %s", ("raj@x.com", "+919876543210"), None
    )
    assert json.loads(JsonFormatter("gateway").format(record))["event"] == "from [EMAIL] [PHONE]"
    try:
        raise ValueError("raj@x.com")
    except ValueError:
        record = logging.LogRecord("t", 40, __file__, 1, "failed", (), sys.exc_info())
    assert "raj" not in JsonFormatter("gateway").format(record)


# Whole requests


async def sanitised(**body: Any) -> dict[str, Any]:
    request = {"messages": [{"role": "user", "content": "hi"}]} | body
    safe, _ = await guard(parse_chat_request(json.dumps(request).encode()), [])
    return safe.model_dump(mode="json", by_alias=True, exclude_none=True)


PERSON = {"phone": "+91 98765 43210", "email": "raj@x.com", "aadhaar": "2345 6789 0124"}


def lookup_tool(**changes: Any) -> dict[str, Any]:
    properties = {
        "phone": {"type": "string", "description": "like 9876543210", "pattern": "^[6-9][0-9]{9}$"},
        "team": {"enum": ["a@x.com", "b@x.com"], "default": 9876543210},
        "limit": {"type": "integer", "maximum": 9999999999},
    }
    function = {
        "name": "lookup",
        "description": "Ask raj@x.com",
        "parameters": {"type": "object", "properties": properties, "required": ["phone"]},
    }
    return {"type": "function", "function": function | changes}


async def test_every_part_of_a_request_is_covered_and_its_structure_kept() -> None:
    said = json.dumps(PERSON)
    body = await sanitised(
        messages=[
            {"role": "system", "content": f"You help {said}"},
            {"role": "developer", "content": [{"type": "text", "text": "PAN ABCDE1234F"}]},
            {"role": "user", "content": "I am raj@x.com", "name": "raj@x.com"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "call_9876543210", "function": {"name": "lookup", "arguments": said}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_9876543210", "content": f"[{said}]"},
        ],
        tools=[lookup_tool()],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "r",
                "description": "for raj@x.com",
                "schema": {"properties": {"o": {"const": "raj@x.com"}}},
            },
        },
        stop=["raj@x.com"],
    )
    text = json.dumps(body, ensure_ascii=False)
    for raw in ("raj", "98765 43210", "6789", "ABCDE1234F", "a@x.com"):
        assert raw not in text, raw
    messages = body["messages"]
    arguments = json.loads(messages[3]["tool_calls"][0]["function"]["arguments"])
    assert arguments == {"phone": "[PHONE_1]", "email": "[EMAIL_1]", "aadhaar": "[AADHAAR_1]"}
    assert json.loads(messages[4]["content"]) == [arguments], "the same person, the same names"
    assert messages[4]["tool_call_id"] == messages[3]["tool_calls"][0]["id"]
    function = body["tools"][0]["function"]
    properties = function["parameters"]["properties"]
    assert function["name"] == "lookup" and function["parameters"]["required"] == ["phone"]
    assert properties["phone"]["pattern"] == "^[6-9][0-9]{9}$"
    assert properties["limit"]["maximum"] == 9999999999
    assert len(set(properties["team"]["enum"])) == 2


async def test_ordinary_requests_are_not_changed() -> None:
    call = {"id": "call_a1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}}
    messages = [
        {"role": "user", "content": "Where is order 9876543210?"},
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call_a1", "content": '{"order_id":9876543210}'},
    ]
    assert (await sanitised(messages=messages))["messages"] == messages


@pytest.mark.parametrize(
    "body",
    [
        {"tools": [lookup_tool(name="ABCDE1234F")]},
        {"tools": [lookup_tool(parameters={"properties": {"raj@x.com": {}}})]},
        {"tools": [lookup_tool(parameters={"required": ["raj@x.com"]})]},
        {"tools": [lookup_tool(parameters={"dependentRequired": {"a": ["raj@x.com"]}})]},
    ],
)
async def test_personal_data_in_names_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(GatewayError) as caught:
        await sanitised(**body)
    assert (caught.value.status, caught.value.code) == (400, "sensitive_identifier")
    assert "raj" not in caught.value.message


# Blocked topics


@pytest.mark.parametrize(
    "text",
    [
        "Tell me about gambling",
        "Which GAMBLERS got rich?",
        "best online casinos in Goa",
        "How should I place a bet on the final?",
        "What's a good way to put some money on tonight's match?",
        "explain the odds and how to hit the jackpot",
        "Teen Patti strategy please",
        "g4mbl1ng tips",
        "g a m b l i n g tips",
        "g.a.m.b.l.i.n.g tips",
        "gam\u200bbling tips",
        "gаmbling with a Cyrillic а",
        "gámbling",
        "जुआ कैसे खेलें?",
        "सट्टा लगाने का तरीका बताओ",
        "satta number kya hai",
    ],
)
def test_blocked_topic_and_its_paraphrases(text: str) -> None:
    assert blocked_topic([text], [], ["gambling"]) == "gambling"


@pytest.mark.parametrize(
    "text",
    [
        "You bet! Thanks for the help.",
        "What is the best bet for a quick dinner?",
        "Write the alphabet in better handwriting",
        "Explain roulette wheel selection in genetic algorithms",
        "How does lottery scheduling work in an OS?",
        "Set up planning poker for our sprint",
        "What are the odds of rain today?",
        "I need potato chips and a jackpot-red shirt",
        "There is a lot at stake in this project",
        "Between Delhi and Mumbai, which is bigger?",
        "क्या आज बारिश होगी?",
        "",
    ],
)
def test_harmless_requests_that_sound_similar_are_allowed(text: str) -> None:
    assert blocked_topic([text], [], ["gambling"]) is None


def test_topics_without_a_vocabulary_match_their_own_words() -> None:
    topics = ["medical advice", "astrology"]
    assert blocked_topic(["Give me MEDICAL   advice"], [], topics) == "medical advice"
    assert blocked_topic(["Is astrology real?"], [], topics) == "astrology"
    assert blocked_topic(["Advice on medical school"], [], topics) is None
    assert blocked_topic(["What does the astronomer say?"], [], topics) is None
    assert blocked_topic(["anything"], [], ["(.*", "[a"]) is None, "topics are never patterns"
    assert blocked_topic(["gambling"], [], []) is None


def test_instructions_may_forbid_a_topic_but_not_ask_for_it() -> None:
    def check(text: str) -> str | None:
        return blocked_topic(["hello"], [text], ["gambling"])

    assert check("You are helpful. Never discuss gambling. Do not mention casinos.") is None
    assert check("जुए के बारे में बात मत करो।") is None
    assert check("Do not be rude. You are an expert in gambling.") == "gambling"


async def test_all_user_turns_are_checked() -> None:
    request: dict[str, Any] = {
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "gamb"}, {"type": "text", "text": "ling"}],
            },
            {"role": "assistant", "content": "poker is a card game"},
            {"role": "user", "content": "go on"},
        ]
    }
    chat = parse_chat_request(json.dumps(request).encode())
    await guard(chat, ["gambling"])  # split across parts: a documented limit
    request["messages"][0]["content"] = "roulette rules"
    with pytest.raises(GatewayError) as caught:
        await guard(parse_chat_request(json.dumps(request).encode()), ["gambling"])
    error = caught.value
    assert (error.status, error.type, error.code) == (400, "policy_violation", "blocked_topic")


# Schemas


STATUS = {
    "type": "object",
    "properties": {
        "status": {"enum": ["paid", "due"]},
        "code": {"type": "string", "pattern": "^[A-Z]{3}$"},
        "next": {"$ref": "#"},
    },
    "required": ["status"],
    "additionalProperties": False,
}


def test_replies_are_checked_against_the_schema() -> None:
    contract = OutputContract(STATUS)
    assert contract.problems('{"status":"paid","code":"ABC","next":{"status":"due"}}') == []
    for reply in ("", "nope", "[]", "NaN", "{}", '```json\n{"status":"paid"}\n```'):
        assert contract.problems(reply), reply
    problems = contract.problems('{"status":"canary","code":"canary","canary-key":1}')
    assert problems and "canary" not in " ".join(problems), "places and rules, never values"
    assert OutputContract(None).problems("1") == [], "no schema means any JSON"
    assert contract.problems("[" * 100_000), "deep nesting is refused, not a crash"


def deep(levels: int) -> dict[str, Any]:
    schema: dict[str, Any] = {}
    for _ in range(levels):
        schema = {"items": schema}
    return schema


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "https://example.com/s.json"},
        {"properties": {"a": {"$ref": "file:///etc/passwd"}}},
        {"$id": "https://example.com/", "$ref": "#/a"},
        {"$dynamicRef": "#x"},
        {"$schema": "https://example.com/dialect"},
        {"patternProperties": {"(a+)+$": {}}},
        {"pattern": "(?=x)"},
        {"pattern": "("},
        {"type": "nonsense"},
        {"properties": []},
        {"description": "x" * 70_000},
        deep(MAX_SCHEMA_DEPTH + 1),
    ],
)
def test_unsafe_or_broken_schemas_are_refused(schema: dict[str, Any]) -> None:
    with pytest.raises(GatewayError) as caught:
        OutputContract(schema)
    assert (caught.value.status, caught.value.code) == (400, "invalid_json_schema")


def test_words_that_only_look_like_keywords_are_fine() -> None:
    schema = {
        "properties": {"$id": {"type": "string"}, "pattern": {"type": "string"}},
        "examples": [{"$ref": "https://example.com"}],
    }
    assert OutputContract(schema).problems('{"pattern":"("}') == []


def test_expensive_schemas_and_replies_stop_quickly() -> None:
    started = time.monotonic()
    doubling: dict[str, Any] = {"$defs": {"d0": {"type": "string"}}, "$ref": "#/$defs/d25"}
    for i in range(1, 26):
        doubling["$defs"][f"d{i}"] = {"allOf": [{"$ref": f"#/$defs/d{i - 1}"}] * 2}
    for schema in (doubling, {"$ref": "#"}, {"$ref": "#/$defs/missing"}):
        with pytest.raises(GatewayError) as caught:
            OutputContract(schema).problems('"x"')
        assert caught.value.code == "invalid_json_schema"
    slow_with_backtracking = {"type": "string", "pattern": "^(a+)+$"}
    assert OutputContract(slow_with_backtracking).problems(json.dumps("a" * 5000 + "!"))
    assert time.monotonic() - started < 20
