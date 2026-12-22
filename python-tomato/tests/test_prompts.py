"""The prompt registry: templates, versions, promotion, and what the gateway does with them."""

import asyncio
import json
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import asyncpg
import httpx
import pytest
from openai import AsyncOpenAI, NotFoundError
from pydantic import ValidationError
from redis.asyncio import Redis
from starlette.responses import JSONResponse

from shared.prompts import PromptContent, PromptError, use_prompt
from tests.conftest import Gateway, Upstream, answer, real_mode
from tests.platforms import Platform, bearer, eventually

QUESTION = [{"role": "user", "content": "What is the capital of France?"}]


def template(text: str, role: str = "system", **variables: Any) -> dict[str, Any]:
    return {"messages": [{"role": role, "content": text}], "variables": variables}


def fill(content: dict[str, Any], **values: Any) -> str:
    return PromptContent.model_validate(content).render(values)[0]["content"]


# Templates


def test_values_are_inserted_once_and_never_interpreted() -> None:
    greeting = template("Hi {{ name }}, {{name}} & {{other}}", name={}, other={})
    hostile = "{{other}} {0} %s \\1 \\g<1> {% raw %} ${x} __import__('os')"
    filled = fill(greeting, name=hostile, other="B")
    assert filled == f"Hi {hostile}, {hostile} & B"


@pytest.mark.parametrize(
    "text",
    [
        "{{a.b}}",
        "{{a|upper}}",
        "{{ a() }}",
        "{{1+1}}",
        "{{A}}",
        "{{",
        "{{a",
        "{{{{a}}}}",
        "{{\na}}",
    ],
)
def test_a_placeholder_can_only_be_a_name(text: str) -> None:
    with pytest.raises(ValidationError):
        PromptContent.model_validate(template(text, a={}))


def test_placeholders_and_variables_must_match() -> None:
    with pytest.raises(ValidationError, match="no variable: b"):
        PromptContent.model_validate(template("{{a}} {{b}}", a={}))
    with pytest.raises(ValidationError, match="never used: b"):
        PromptContent.model_validate(template("{{a}}", a={}, b={}))


@pytest.mark.parametrize(
    ("variable", "value", "problem"),
    [
        ({}, 7, "must be a string"),
        ({"max_length": 3}, "four", "at most 3 characters"),
        ({"choices": ["x", "y"]}, "z", "must be one of: x, y"),
        ({}, "\ud800", "not valid text"),
        ({"type": "integer"}, "7", "must be an integer"),
        ({"type": "integer"}, 7.5, "must be an integer"),
        ({"type": "integer"}, True, "must be an integer"),
        ({"type": "integer"}, 10**400, "out of range"),
        ({"type": "number"}, float("nan"), "out of range"),
        ({"type": "boolean"}, 1, "must be true or false"),
        ({}, None, "missing: secret"),
    ],
)
def test_wrong_values_are_named_but_never_repeated(
    variable: dict[str, Any], value: Any, problem: str
) -> None:
    with pytest.raises(PromptError, match=problem) as caught:
        fill(template("{{secret}}", secret=variable), secret=value)
    assert "secret" in str(caught.value)
    assert "four" not in str(caught.value)


def test_types_defaults_and_unknown_names() -> None:
    content = template(
        "{{n}} {{x}} {{b}} {{d}}",
        n={"type": "integer"},
        x={"type": "number"},
        b={"type": "boolean"},
        d={"default": "later"},
    )
    assert fill(content, n=3, x=0.5, b=False) == "3 0.5 false later"
    with pytest.raises(PromptError, match="does not use") as caught:
        fill(content, n=3, x=0.5, b=False, private_name=1)
    assert "private_name" not in str(caught.value)
    with pytest.raises(ValidationError, match="default must be an integer"):
        PromptContent.model_validate(template("{{n}}", n={"type": "integer", "default": "3"}))


def test_a_small_prompt_cannot_grow_without_limit() -> None:
    with pytest.raises(PromptError, match="fill in more than"):
        fill(template("{{a}}" * 5_000, a={}), a="x" * 1_000)


def test_the_client_helper_checks_before_sending() -> None:
    made = use_prompt("refund-classifier", {"request": "hi"}, version=2)
    assert made == {
        "extra_body": {
            "tomato": {"prompt": "refund-classifier", "version": 2, "variables": {"request": "hi"}}
        }
    }
    with pytest.raises(ValidationError):
        use_prompt("Not A Name")


# The admin API


class Registry:
    def __init__(self, platform: Platform, url: str, key: str) -> None:
        self.platform, self.team, self.key = platform, url, key
        self.url = f"{url}/prompts/greeter"

    async def save(self, content: dict[str, Any], status: int = 201) -> httpx.Response:
        reply = await self.platform.admin.post(f"{self.url}/versions", json=content)
        assert reply.status_code == status, reply.text
        return reply

    async def promote(self, version: int, expected: int | None) -> httpx.Response:
        body = {"version": version, "expected_active": expected}
        return await self.platform.admin.post(f"{self.url}/promote", json=body)

    async def roll_back(self, expected: int) -> httpx.Response:
        body = {"expected_active": expected}
        return await self.platform.admin.post(f"{self.url}/rollback", json=body)

    async def ask(self, headers: Any = None, **body: Any) -> httpx.Response:
        body = {"model": "auto", "messages": QUESTION, "tomato": {"prompt": "greeter"}} | body
        return await self.platform.gateway.post(
            "/v1/chat/completions", json=body, headers=bearer(self.key) | (headers or {})
        )

    async def used(self) -> str:
        reply = await self.ask()
        assert reply.status_code == 200, reply.text
        return reply.headers["x-tomato-prompt"]

    async def uses(self, version: int) -> None:
        async def done() -> bool:
            return await self.used() == f"greeter@{version}"

        await eventually(done)


async def new_registry(platform: Platform, **config: Any) -> Registry:
    url, issued = await platform.team(rpm=10_000, **config)
    made = await platform.admin.post(f"{url}/prompts", json={"name": "greeter"})
    assert made.status_code == 201, made.text
    return Registry(platform, url, issued["api_key"])


@pytest.fixture
async def registry(platform: Platform) -> AsyncIterator[Registry]:
    yield await new_registry(platform)


@pytest.mark.integration
async def test_versions_are_numbered_and_cannot_change(registry: Registry) -> None:
    saved = [
        (await registry.save(template(f"v{n}", role="system") | {"note": f"n{n}"})).json()
        for n in (1, 2)
    ]
    assert [version["number"] for version in saved] == [1, 2]
    detail = (await registry.platform.admin.get(registry.url)).json()
    assert detail["active_version"] is None
    assert [v["note"] for v in detail["versions"]] == ["n2", "n1"]
    for change in ("UPDATE prompt_versions SET note = 'x'", "DELETE FROM prompt_versions"):
        with pytest.raises(asyncpg.RaiseError, match="append-only"):
            await registry.platform.sql(change)


@pytest.mark.integration
async def test_simultaneous_saves_get_their_own_numbers(registry: Registry) -> None:
    replies = await asyncio.gather(*[registry.save(template(f"v{n}")) for n in range(6)])
    assert sorted(reply.json()["number"] for reply in replies) == [1, 2, 3, 4, 5, 6]


@pytest.mark.integration
async def test_what_cannot_be_saved(registry: Registry) -> None:
    await registry.save(template("Write to someone@example.com"), status=422)
    await registry.save(template("a\u0000b"), status=422)
    await registry.save(template("{{missing}}"), status=422)
    await registry.save(template("{{a}}", a={"default": "PAN ABCPE1234F"}), status=422)
    again = await registry.platform.admin.post(f"{registry.team}/prompts", json={"name": "greeter"})
    assert again.status_code == 409


@pytest.mark.integration
async def test_previews_fill_in_values_and_hide_personal_details(registry: Registry) -> None:
    content = template("Hello {{name}}", name={})
    await registry.save(content)
    admin, values = registry.platform.admin, {"values": {"name": "me@example.com"}}
    for reply in (
        await admin.post(f"{registry.url}/versions/1/preview", json=values),
        await admin.post(f"{registry.team}/prompts/preview", json=values | {"content": content}),
    ):
        assert reply.status_code == 200, reply.text
        assert reply.json()["messages"] == [{"role": "system", "content": "Hello [EMAIL_1]"}]
        assert reply.json()["redactions"] == {"email": 1}
    missing = await admin.post(f"{registry.url}/versions/1/preview", json={})
    assert (missing.status_code, missing.json()["detail"]) == (422, "variables is missing: name")


@pytest.mark.integration
async def test_diffs_show_lines_and_variables(registry: Registry) -> None:
    await registry.save(template("Be kind.\nSay {{a}}\n--- end", a={}))
    await registry.save(template("Be brief.\nSay {{b}}\n--- end", b={}))
    query = {"before": 1, "after": 2}
    seen = (await registry.platform.admin.get(f"{registry.url}/diff", params=query)).json()
    assert {"-Be kind.", "+Be brief.", " --- end"} <= set(seen["lines"])
    assert (seen["variables_added"], seen["variables_removed"]) == (["b"], ["a"])
    query["after"] = 9
    missing = await registry.platform.admin.get(f"{registry.url}/diff", params=query)
    assert missing.status_code == 404


@pytest.mark.integration
async def test_only_one_of_several_simultaneous_promotions_wins(registry: Registry) -> None:
    for number in range(1, 6):
        await registry.save(template(f"v{number}"))
    assert (await registry.promote(1, None)).status_code == 200
    replies = await asyncio.gather(*[registry.promote(number, 1) for number in range(2, 6)])
    assert sorted(reply.status_code for reply in replies) == [200, 409, 409, 409]
    winner = next(r.json()["active_version"] for r in replies if r.status_code == 200)
    assert await registry.used() == f"greeter@{winner}"
    releases = (await registry.platform.admin.get(f"{registry.url}/releases")).json()
    assert [(r["version"], r["previous"]) for r in releases] == [(winner, 1), (1, None)]


@pytest.mark.integration
async def test_promotion_and_rollback_reach_a_running_gateway(registry: Registry) -> None:
    """The platform's settings cache lasts 60 seconds, so only the notification explains this."""
    for number in (1, 2, 3):
        await registry.save(template(f"v{number}"))
    unreleased = await registry.ask()
    assert unreleased.json()["error"]["code"] == "prompt_not_found"

    expected: int | None = None
    for number in (1, 2, 3):
        assert (await registry.promote(number, expected)).status_code == 200
        await registry.uses(number)
        expected = number
    for left, back in ((3, 2), (2, 1)):  # further back each time, not back and forth
        assert (await registry.roll_back(left)).json()["active_version"] == back
        await registry.uses(back)
    assert (await registry.roll_back(1)).status_code == 409
    assert (await registry.roll_back(3)).status_code == 409
    assert (await registry.promote(9, 1)).status_code == 404
    releases = (await registry.platform.admin.get(f"{registry.url}/releases")).json()
    assert [r["action"] for r in releases] == ["rolled_back"] * 2 + ["promoted"] * 3
    audit = (await registry.platform.admin.get("/api/admin/audit?limit=200")).json()
    assert [e["action"] for e in audit if e["action"].startswith("prompt.")] == [
        *["prompt.rolled_back"] * 2,
        *["prompt.promoted"] * 3,
        *["prompt.version_created"] * 3,
        "prompt.created",
    ]


@pytest.mark.integration
async def test_a_team_cannot_reach_another_teams_prompts(registry: Registry) -> None:
    await registry.save(template("v1"))
    await registry.promote(1, None)
    other_url, issued = await registry.platform.team()
    assert (await registry.platform.admin.get(f"{other_url}/prompts/greeter")).status_code == 404
    registry.key = issued["api_key"]
    reply = await registry.ask()
    assert (reply.status_code, reply.json()["error"]["code"]) == (404, "prompt_not_found")


# The gateway


@pytest.mark.integration
async def test_what_a_provider_receives(
    start_platform: Callable[..., Awaitable[Platform]],
    upstream: Upstream,
    caplog: pytest.LogCaptureFixture,
) -> None:
    upstream.reply = answer("ok")
    registry = await new_registry(await start_platform(**real_mode(upstream)))
    await registry.save(template("Help {{name}}. Secret recipe.", name={}))
    options = {"prompt": "greeter", "version": 1, "variables": {"name": "me@example.com"}}
    reply = await registry.ask(tomato=options)
    assert reply.status_code == 200, reply.text
    assert reply.headers["x-tomato-prompt"] == "greeter@1"
    assert reply.headers["x-tomato-redactions"] == "email=1"
    assert upstream.requests[0]["messages"] == [
        {"role": "system", "content": "Help [EMAIL_1]. Secret recipe."},
        *QUESTION,
    ]
    assert "tomato" not in upstream.requests[0]
    assert "me@example.com" not in caplog.text
    assert "Secret recipe" not in caplog.text

    whole = {"messages": [{"role": "user", "content": "Only {{a}}"}], "variables": {"a": {}}}
    await registry.save(whole)
    options = {"prompt": "greeter", "version": 2, "variables": {"a": "this"}}
    assert (await registry.ask(messages=[], tomato=options)).status_code == 200
    assert upstream.requests[1]["messages"] == [{"role": "user", "content": "Only this"}]


@pytest.mark.integration
async def test_a_request_keeps_the_version_it_started_with(
    start_platform: Callable[..., Awaitable[Platform]], upstream: Upstream
) -> None:
    """The first provider reply is an error that is retried, and a promotion happens before it."""
    registry = await new_registry(await start_platform(**real_mode(upstream)))
    for number in (1, 2):
        await registry.save(template(f"v{number}"))
    await registry.promote(1, None)
    upstream.gate = threading.Event()
    replies = iter([httpx.codes.INTERNAL_SERVER_ERROR, None])

    def reply() -> Any:
        failing = next(replies, None)
        return JSONResponse({}, failing) if failing else answer("ok")()

    upstream.reply = reply
    asked = asyncio.create_task(registry.ask())

    async def received() -> bool:
        return bool(upstream.requests)

    await eventually(received)
    await registry.promote(2, 1)
    upstream.gate.set()
    first = await asked
    assert first.headers["x-tomato-prompt"] == "greeter@1"
    assert [r["messages"][0]["content"] for r in upstream.requests] == ["v1", "v1"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"tomato": {"prompt": "greeter", "version": 7}}, 404, "prompt_not_found"),
        ({"tomato": {"prompt": "nothing-here"}}, 404, "prompt_not_found"),
        ({"tomato": {"prompt": "greeter"}}, 400, "invalid_prompt_variables"),
        ({"tomato": {"version": 1}}, 400, None),
        ({"tomato": {"prompt": "greeter", "surprise": 1}}, 400, None),
        ({"messages": [], "tomato": None}, 400, None),
        ({"messages": [], "tomato": {"strict_model": True}}, 400, None),
        ({"model": "auto", "tomato": {"strict_model": True}}, 400, "unknown_model"),
    ],
)
async def test_refused_requests(
    registry: Registry, body: dict[str, Any], status: int, code: str | None
) -> None:
    await registry.save(template("{{a}}", a={}))
    await registry.promote(1, None)
    reply = await registry.ask(**body)
    assert reply.status_code == status, reply.text
    if code:
        assert reply.json()["error"]["code"] == code


@pytest.mark.integration
async def test_strict_model_never_substitutes(
    start_platform: Callable[..., Awaitable[Platform]], upstream: Upstream
) -> None:
    registry = await new_registry(await start_platform(**real_mode(upstream)))
    upstream.gate = None
    body: dict[str, Any] = {"model": "openai/gpt-oss-20b", "tomato": {"strict_model": True}}
    failed = await registry.ask(**body)  # the scripted provider answers 500
    assert failed.status_code >= 500
    assert {request["model"] for request in upstream.requests} == {"openai/gpt-oss-20b"}
    upstream.requests.clear()
    await registry.ask(model="openai/gpt-oss-20b", tomato=None)
    assert len({request["model"] for request in upstream.requests}) > 1
    chaos = {"X-Tomato-Chaos": "fail-provider=groq"}
    assert (await registry.ask(headers=chaos, **body)).status_code == 503


@pytest.mark.integration
async def test_the_cache_tells_prompt_versions_apart(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    # Slow test machines must not be mistaken for an unavailable cache.
    registry = await new_registry(await start_platform(TOMATO_CACHE_TIMEOUT_SECONDS="5"))

    async def warm() -> bool:
        seen = (await registry.ask(tomato=None)).headers["x-tomato-cache"]
        return "warming_up" not in seen

    await eventually(warm, limit=30)
    # The same words, so only the version differs.
    for _ in (1, 2):
        await registry.save(template("Answer briefly."))
    await registry.promote(1, None)

    async def seen() -> str:
        return (await registry.ask()).headers["x-tomato-cache"].split(";")[0]

    assert await seen() == "miss"

    async def hit() -> bool:
        return await seen() == "hit"

    await eventually(hit)
    await registry.promote(2, 1)
    seen_first: list[str] = []

    async def switched() -> bool:
        reply = await registry.ask()
        if reply.headers["x-tomato-prompt"] == "greeter@2":
            seen_first.append(reply.headers["x-tomato-cache"].split(";")[0])
        return bool(seen_first)

    await eventually(switched)
    assert seen_first == ["miss"]
    await registry.save({"messages": [{"role": "user", "content": "Is {{a}}?"}]} | VARIABLE_A)
    filled = {"prompt": "greeter", "version": 3, "variables": {"a": "it open"}}
    reply = await registry.ask(messages=[], tomato=filled)
    assert reply.headers["x-tomato-cache"] == "bypass; reason=prompt_template"


VARIABLE_A: dict[str, Any] = {"variables": {"a": {}}}


@pytest.mark.integration
async def test_the_official_sdk_can_use_a_prompt(
    registry: Registry, gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer("ok")
    await registry.save(template("Be kind to {{name}}.", name={}))
    await registry.promote(1, None)
    async with AsyncOpenAI(base_url=f"{gateway.url}/v1", api_key=registry.key) as client:
        messages: Any = QUESTION
        raw = await client.chat.completions.with_raw_response.create(
            model="auto", messages=messages, **use_prompt("greeter", {"name": "Asha"})
        )
        assert raw.headers["x-tomato-prompt"] == "greeter@1"
        with pytest.raises(NotFoundError):
            await client.chat.completions.create(
                model="auto", messages=messages, **use_prompt("greeter", version=5)
            )


@pytest.mark.integration
async def test_the_trace_names_the_version(registry: Registry) -> None:
    await registry.save(template("Hello."))
    await registry.promote(1, None)
    request_id = (await registry.ask()).headers["x-request-id"]
    async with Redis.from_url(os.environ["TOMATO_REDIS_URL"]) as redis, asyncio.timeout(10):
        while True:
            entries: Any = await redis.xrange("tomato:traces")
            events = [json.loads(next(iter(fields.values()))) for _, fields in entries]
            if mine := [event for event in events if event.get("request_id") == request_id]:
                break
            await asyncio.sleep(0.05)
    assert mine[0]["prompt_version"] == "greeter@1"
