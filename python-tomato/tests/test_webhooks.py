"""The spend alert sender: only public https addresses, the checked address is the one called,
and nothing it is answered with can hold it up or send it elsewhere."""

import asyncio
import hashlib
import hmac
import ipaddress
from collections.abc import AsyncIterator, Iterator

import pytest
from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse, Response, StreamingResponse

from shared.webhooks import (
    Address,
    RefusedAddress,
    check_address,
    new_secret,
    post,
    sign,
)
from tests.conftest import serve


def resolver(*answers: str):  # type: ignore[no-untyped-def]
    async def resolve(host: str, port: int) -> list[Address]:
        return [ipaddress.ip_address(answer) for answer in answers]

    return resolve


def test_the_signature_covers_the_timestamp_and_body() -> None:
    expected = hmac.new(b"whsec_test", b'1798090000.{"a":1}', hashlib.sha256).hexdigest()
    assert sign("whsec_test", "1798090000", b'{"a":1}') == f"sha256={expected}"
    assert sign("whsec_test", "1798090001", b'{"a":1}') != f"sha256={expected}"


def test_new_secrets_are_long_and_different() -> None:
    first, second = new_secret(), new_secret()
    assert first.startswith("whsec_") and len(first) >= 40 and first != second


@pytest.mark.parametrize(
    ("url", "answers"),
    [
        ("http://hooks.example.com/x", ("93.184.215.14",)),
        ("https://127.0.0.1/x", ()),
        ("https://10.0.0.1/x", ()),
        ("https://169.254.169.254/latest", ()),
        ("https://[::1]/x", ()),
        ("https://localhost/x", ("127.0.0.1",)),
        ("https://control:8000/api/admin/teams", ("172.18.0.5",)),
        ("https://hooks.example.com/x", ("100.64.0.1",)),
        ("https://hooks.example.com/x", ("224.0.0.1",)),
        ("ftp://hooks.example.com/x", ("93.184.215.14",)),
        ("https://user:pass@hooks.example.com/x", ("93.184.215.14",)),
        ("https:///x", ()),
    ],
)
async def test_http_and_private_addresses_are_refused(url: str, answers: tuple[str, ...]) -> None:
    with pytest.raises(RefusedAddress) as refused:
        await check_address(url, allow_private=False, resolve=resolver(*answers))
    assert "_" not in str(refused.value), "a plain-words reason"


async def test_a_host_with_any_private_address_is_refused() -> None:
    with pytest.raises(RefusedAddress, match="private"):
        await check_address(
            "https://hooks.example.com/x",
            allow_private=False,
            resolve=resolver("93.184.215.14", "192.168.1.10"),
        )


async def test_a_host_that_does_not_resolve_is_refused() -> None:
    with pytest.raises(RefusedAddress, match="could not be found"):
        await check_address("https://hooks.example.com/x", allow_private=False, resolve=resolver())


async def test_a_public_https_address_is_accepted() -> None:
    checked = await check_address(
        "https://hooks.example.com:8443/tomato?x=1",
        allow_private=False,
        resolve=resolver("93.184.215.14"),
    )
    assert (checked.host, checked.port, str(checked.ip)) == (
        "hooks.example.com",
        8443,
        "93.184.215.14",
    )


async def test_private_addresses_pass_only_when_allowed() -> None:
    checked = await check_address("http://127.0.0.1:9/x", allow_private=True)
    assert str(checked.ip) == "127.0.0.1"


@pytest.fixture
def receiver() -> Iterator[tuple[str, list[dict[str, str]]]]:
    app, seen = FastAPI(), []

    @app.post("/ok")
    async def ok(request: Request) -> Response:
        seen.append(dict(request.headers) | {"body": (await request.body()).decode()})
        return Response(status_code=204)

    @app.post("/slow")
    async def slow() -> Response:
        await asyncio.sleep(3)
        return Response()

    @app.post("/moved")
    async def moved() -> Response:
        return RedirectResponse("/ok", status_code=302)

    @app.post("/huge")
    async def huge() -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(10_000):
                yield b"x" * 1024
                await asyncio.sleep(0)

        return StreamingResponse(chunks(), status_code=500)

    server, url = serve(app)
    yield url, seen
    server.should_exit = True


async def test_the_request_goes_to_the_checked_address(
    receiver: tuple[str, list[dict[str, str]]],
) -> None:
    url, seen = receiver
    port = url.rsplit(":", 1)[1]
    # The name does not exist: only the checked address can be what was called.
    checked = await check_address(
        f"http://hooks.example.test:{port}/ok", allow_private=True, resolve=resolver("127.0.0.1")
    )
    result = await post(checked, b'{"a":1}', {"X-Tomato-Alert-Id": "x"})
    assert result == "204"
    assert seen[0]["host"] == f"hooks.example.test:{port}"
    assert seen[0]["body"] == '{"a":1}' and seen[0]["x-tomato-alert-id"] == "x"


async def test_slow_redirecting_and_huge_answers_fail_without_following(
    receiver: tuple[str, list[dict[str, str]]],
) -> None:
    url, seen = receiver
    results = {}
    for path in ("slow", "moved", "huge"):
        checked = await check_address(f"{url}/{path}", allow_private=True)
        results[path] = await post(checked, b"{}", {}, seconds=0.5)
    assert results == {"slow": "timeout", "moved": "redirect 302", "huge": "500"}
    assert seen == [], "the redirect was not followed"


async def test_a_closed_port_is_a_result_not_an_error() -> None:
    checked = await check_address("http://127.0.0.1:9/x", allow_private=True)
    # Linux refuses at once; Windows retries a refused connection until the time runs out.
    assert await post(checked, b"{}", {}, seconds=1) in {"unreachable", "timeout"}
