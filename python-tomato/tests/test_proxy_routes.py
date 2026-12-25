"""The real proxy and its Docker-free stand-in must route identically."""

import asyncio
import json
import re
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.responses import Response, StreamingResponse

from devtools.dev_proxy import REMOVED_HEADERS, RESPONSE_HEADERS, ROUTES, create_proxy, resolve
from tests.conftest import serve

INFRA = Path(__file__).resolve().parents[2] / "infra"
ROUTES_FILE = INFRA / "routes.caddy"


def caddy_routes() -> tuple[tuple[str, str | None], ...]:
    text = ROUTES_FILE.read_text(encoding="utf-8")
    blocks = re.findall(r"^\thandle (\S+) \{\n(.*?)^\t\}", text, re.MULTILINE | re.DOTALL)
    routes: list[tuple[str, str | None]] = []
    for pattern, body in blocks:
        upstream = re.search(r"reverse_proxy ([\w-]+):", body)
        routes.append((pattern, upstream.group(1) if upstream else None))
    return tuple(routes)


def test_dev_proxy_matches_caddyfile() -> None:
    assert caddy_routes() == ROUTES


def test_dev_proxy_sends_the_caddy_response_headers() -> None:
    text = ROUTES_FILE.read_text(encoding="utf-8")
    block = re.search(r"^\theader \{\n(.*?)^\t\}", text, re.MULTILINE | re.DOTALL)
    assert block is not None
    lines = [line.strip() for line in block.group(1).splitlines() if line.strip()]
    removed = {line[1:].lower() for line in lines if line.startswith("-")}
    added = dict(line.split(" ", 1) for line in lines if not line.startswith("-"))
    assert {name.lower(): value for name, value in added.items()} == RESPONSE_HEADERS
    assert removed == REMOVED_HEADERS


@pytest.mark.parametrize("name", ["Caddyfile", "Caddyfile.deploy"])
def test_local_and_deployed_proxies_serve_the_same_routes(name: str) -> None:
    text = (INFRA / name).read_text(encoding="utf-8")
    assert "import routes.caddy" in text
    sites = re.findall(r"^(\S[^\n{]*)\{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    served = [address.strip() for address, body in sites if "import tomato_routes" in body]
    expected = [":8080"] if name == "Caddyfile" else ["{$TOMATO_DOMAIN}", "http://:8080"]
    assert served == expected
    assert "handle " not in text, "routes live in routes.caddy only"


def test_the_api_only_proxy_serves_every_api_route_and_sends_the_rest_to_vercel() -> None:
    text = (INFRA / "Caddyfile.api").read_text(encoding="utf-8")
    assert "import routes.caddy" in text
    sites = dict(re.findall(r"^(\S[^\n{]*)\{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL))
    assert [address.strip() for address in sites] == ["{$TOMATO_DOMAIN}", "http://:8080"]
    for body in sites.values():
        assert "import tomato_api" in body
        assert "tomato_routes" not in body, "no route to a web container"
        assert "reverse_proxy" not in body, "routes live in routes.caddy only"
    public = sites["{$TOMATO_DOMAIN} "]
    assert "redir {$TOMATO_WEB_ORIGIN}{uri} 308" in public
    assert "header ?Cache-Control no-store" in public, "Vercel never keeps an API answer"
    assert 'respond "ok" 200' in sites["http://:8080 "], "the container's health check"


def test_vercel_installs_with_the_pnpm_that_wrote_the_lockfile() -> None:
    web = INFRA.parent / "web-tomato"
    pinned = json.loads((web / "package.json").read_text(encoding="utf-8"))["packageManager"]
    install = json.loads((web / "vercel.json").read_text(encoding="utf-8"))["installCommand"]
    assert pinned in install.split()


def test_the_api_routes_are_all_routes_but_the_web_app() -> None:
    text = ROUTES_FILE.read_text(encoding="utf-8")
    api = re.search(r"^\(tomato_api\) \{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    full = re.search(r"^\(tomato_routes\) \{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    assert api is not None and full is not None
    assert "web:" not in api.group(1)
    assert full.group(1).split() == [
        "import",
        "tomato_api",
        "handle",
        "/*",
        "{",
        "reverse_proxy",
        "web:3000",
        "}",
    ]


@pytest.mark.parametrize(
    ("path", "upstream"),
    [
        ("/v1/chat/completions", "gateway"),
        ("/api/eval/team", "control"),
        ("/api/eval/providers", "control"),
        ("/api/admin/teams", "control"),
        ("/api/client/usage", "control"),
        ("/api/health", "control"),
        ("/api/refunds/x", "refund-agent"),
        ("/api/other", None),
        ("/", "web"),
        ("/v1x", "web"),
    ],
)
def test_paths_reach_their_owner(path: str, upstream: str | None) -> None:
    assert resolve(path) == upstream


@pytest.fixture
def proxied() -> Iterator[tuple[str, threading.Event]]:
    release = threading.Event()
    upstream = FastAPI()

    @upstream.get("/v1/stream")
    async def stream() -> StreamingResponse:
        async def events() -> AsyncIterator[str]:
            yield "data: first\n\n"
            await asyncio.to_thread(release.wait, 10)
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    @upstream.get("/v1/headers")
    async def headers(request: Request) -> dict[str, str]:
        return dict(request.headers)

    @upstream.post("/v1/echo")
    async def echo(request: Request) -> dict[str, str]:
        return {
            "body": (await request.body()).decode(),
            "query": request.url.query,
            "auth": request.headers["authorization"],
        }

    upstream_server, upstream_url = serve(upstream)
    # As devtools.dev_proxy.main runs it. The upstream still sends its own Server header.
    proxy_server, proxy_url = serve(create_proxy({"gateway": upstream_url}), server_header=False)
    yield proxy_url, release
    release.set()
    proxy_server.should_exit = upstream_server.should_exit = True


def test_first_event_arrives_while_the_stream_is_still_open(
    proxied: tuple[str, threading.Event],
) -> None:
    url, release = proxied
    with httpx.stream("GET", f"{url}/v1/stream", timeout=5, trust_env=False) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = response.iter_text()
        # Upstream is blocked until release is set, so a buffering proxy times out here.
        assert next(events) == "data: first\n\n"
        release.set()
        assert "".join(events) == "data: [DONE]\n\n"


def test_proxy_does_not_ask_for_compression_the_caller_did_not(
    proxied: tuple[str, threading.Event],
) -> None:
    with httpx.Client(trust_env=False) as client:
        client.headers.clear()
        sent = client.get(f"{proxied[0]}/v1/headers").json()
    assert "accept-encoding" not in sent
    assert "user-agent" not in sent


def test_replies_carry_the_proxy_headers_and_no_server(
    proxied: tuple[str, threading.Event],
) -> None:
    for path in ("/v1/headers", "/api/unknown"):
        reply = httpx.get(f"{proxied[0]}{path}", trust_env=False)
        assert {name: reply.headers.get(name) for name in RESPONSE_HEADERS} == RESPONSE_HEADERS
        assert reply.headers.get("server") is None, path


def test_request_is_forwarded_unchanged(proxied: tuple[str, threading.Event]) -> None:
    reply = httpx.post(
        f"{proxied[0]}/v1/echo?a=b%20c",
        content="नमस्ते".encode(),
        headers={"Authorization": "Bearer test"},
        trust_env=False,
    )
    assert reply.json() == {"body": "नमस्ते", "query": "a=b%20c", "auth": "Bearer test"}


def test_the_stand_in_never_gives_one_callers_cookie_to_another() -> None:
    upstream = FastAPI()

    @upstream.get("/sign-in")
    async def sign_in(response: Response) -> None:
        response.set_cookie("session", "canary", httponly=True)

    @upstream.get("/who")
    async def who(request: Request) -> dict[str, str]:
        return dict(request.cookies)

    server, address = serve(upstream)
    proxy, public = serve(create_proxy({"web": address}))
    try:
        with httpx.Client(base_url=public) as asha, httpx.Client(base_url=public) as ravi:
            assert asha.get("/sign-in").cookies["session"] == "canary"
            assert asha.get("/who").json() == {"session": "canary"}
            assert ravi.get("/who").json() == {}
    finally:
        server.should_exit = proxy.should_exit = True
