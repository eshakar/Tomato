"""Local stand-in for Caddy when Docker is unavailable. Never deploy this.

infra/routes.caddy holds the real public routes. tests/test_proxy_routes.py fails if the two
route tables or response headers drift apart.
"""

import argparse
from collections.abc import Awaitable, Callable, Mapping
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
import uvicorn
from fastapi import FastAPI, Request
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

# Ordered, first match wins. None means "refuse": unknown API paths never reach the UI.
ROUTES: tuple[tuple[str, str | None], ...] = (
    ("/v1/*", "gateway"),
    ("/api/eval/*", "control"),
    ("/api/admin/*", "control"),
    ("/api/client/*", "control"),
    ("/api/health", "control"),
    ("/api/refunds/*", "refund-agent"),
    ("/api/*", None),
    ("/*", "web"),
)
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# The header block of infra/routes.caddy, which also removes Server. A test keeps them equal.
RESPONSE_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
}
REMOVED_HEADERS = {"server"}
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def resolve(path: str) -> str | None:
    for pattern, upstream in ROUTES:
        if path == pattern or (pattern.endswith("*") and path.startswith(pattern[:-1])):
            return upstream
    return None


def create_proxy(upstreams: Mapping[str, str]) -> FastAPI:
    # No read timeout: a stream may stay quiet for longer than any fixed limit.
    # No cookies either. The client is shared, so a kept one would sign every caller in as whoever
    # signed in last.
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(None, connect=5),
        trust_env=False,
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    )
    client.headers.clear()  # httpx defaults would add headers the caller never sent
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def harden(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for name in REMOVED_HEADERS:
            del response.headers[name]
        response.headers.update(RESPONSE_HEADERS)
        return response

    @app.api_route("/{path:path}", methods=METHODS)
    async def forward(request: Request) -> Response:
        upstream = resolve(request.url.path)
        if upstream is None:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        target: bytes = request.scope["raw_path"]
        if query := request.scope["query_string"]:
            target += b"?" + query
        outgoing = client.build_request(
            request.method,
            httpx.URL(upstreams[upstream]).copy_with(raw_path=target),
            headers=[(k, v) for k, v in request.headers.items() if k not in HOP_BY_HOP],
            content=await request.body(),
        )
        try:
            reply = await client.send(outgoing, stream=True)
        except httpx.TransportError:
            return JSONResponse({"detail": "Upstream unavailable"}, status_code=502)
        response = StreamingResponse(
            reply.aiter_raw(),  # raw and unbuffered, so SSE passes straight through
            status_code=reply.status_code,
            background=BackgroundTask(reply.aclose),
        )
        response.raw_headers = [
            (k.lower(), v) for k, v in reply.headers.raw if k.decode().lower() not in HOP_BY_HOP
        ]
        return response

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream", action="append", required=True, metavar="NAME=URL")
    args = parser.parse_args()
    upstreams = dict(item.split("=", 1) for item in args.upstream)
    uvicorn.run(
        create_proxy(upstreams),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
