"""Smoke checks for a deployment, through its public base URL only.

    python -m devtools.public_check --base-url https://eval.example.org --hooks on [--stream]

Checks TLS and its certificate, HSTS, the HTTP to HTTPS redirect, health, the public routes,
whether the evaluator hooks are present (--hooks on) or absent (--hooks off), and with --stream
one streamed request through the proxy. Sends no credentials it was not given: --stream makes an
evaluator team through the hook, so it needs --hooks on, and in real mode it makes one small paid
provider call, charged to the evaluator pool. Prints no keys.
"""

import argparse
import socket
import ssl
import sys
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

failures = 0
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MIN_CERT_DAYS = 14


def check(name: str, passed: bool, seen: object = "") -> None:
    global failures
    failures += not passed
    print(f"PASS  {name}" if passed else f"FAIL  {name} (saw {seen})", flush=True)


def service(reply: httpx.Response) -> str:
    return str(reply.headers.get("x-tomato-service", ""))


def certificate_days(host: str, port: int) -> float:
    context = ssl.create_default_context()
    with (
        socket.create_connection((host, port), timeout=10) as raw,
        context.wrap_socket(raw, server_hostname=host) as tls,
    ):
        expires = tls.getpeercert()["notAfter"]  # type: ignore[index]
    moment = datetime.fromtimestamp(ssl.cert_time_to_seconds(str(expires)), UTC)
    return (moment - datetime.now(UTC)).total_seconds() / 86400


def check_transport(base: str) -> None:
    parts = urlsplit(base)
    host = parts.hostname or ""
    if parts.scheme != "https":
        check("public base URL uses https", host in LOOPBACK, base)
        return
    try:
        days = certificate_days(host, parts.port or 443)
        check(
            f"certificate is trusted and valid {MIN_CERT_DAYS}+ more days",
            days >= MIN_CERT_DAYS,
            f"{days:.0f} days",
        )
    except (OSError, ssl.SSLError) as error:
        check("certificate is trusted", False, type(error).__name__)
    plain = f"http://{parts.netloc}/status?from=check"
    try:
        reply = httpx.get(plain, follow_redirects=False, timeout=10)
        target = reply.headers.get("location", "")
        check(
            "http redirects to the same https page",
            reply.status_code in (301, 308)
            and target == f"https://{parts.netloc}/status?from=check",
            f"{reply.status_code} {target}",
        )
    except httpx.HTTPError as error:
        check("http redirects to https", False, type(error).__name__)


def check_service(client: httpx.Client, https: bool, hooks: str) -> None:
    health = client.get("/api/health")
    body = health.json() if health.status_code == 200 else {}
    check("health is 200 and ok", body.get("status") == "ok", health.status_code)
    for item in body.get("dependencies", []) + body.get("services", []):
        check(f"{item['name']} is ok", item["state"] == "ok", item["state"])
    if https:
        hsts = health.headers.get("strict-transport-security", "")
        check("HSTS is sent for a year", "max-age=31536000" in hsts, hsts or "nothing")
    for header, value in (("x-content-type-options", "nosniff"), ("x-frame-options", "DENY")):
        check(
            f"{header} is {value}", health.headers.get(header) == value, health.headers.get(header)
        )
    check(
        "the proxy names no server software",
        "server" not in health.headers,
        health.headers.get("server"),
    )

    page = client.get("/")
    check("console loads", page.status_code == 200, page.status_code)
    for method, path, status, owner in (
        ("GET", "/healthz", 200, "web"),
        ("GET", "/v1/chat/completions", 405, "gateway"),
        ("POST", "/v1/chat/completions", 401, "gateway"),
        ("GET", "/api/admin/teams", 401, "control"),
        ("GET", "/api/refunds/orders", 401, "refund-agent"),
        ("GET", "/api/unknown", 404, ""),
    ):
        reply = client.request(method, path)
        seen = f"{reply.status_code} from '{service(reply)}'"
        who = owner or "the proxy"
        check(
            f"{method} {path} is {status} from {who}",
            (reply.status_code, service(reply)) == (status, owner),
            seen,
        )

    providers = client.get("/api/eval/providers")
    if hooks == "on":
        check("evaluator hooks are on", providers.status_code == 200, providers.status_code)
    elif hooks == "off":
        check("evaluator hooks are absent", providers.status_code == 404, providers.status_code)
        made = client.post("/api/eval/team")
        check("no evaluator team can be made", made.status_code == 404, made.status_code)


def check_stream(client: httpx.Client) -> None:
    made = client.post("/api/eval/team", json={"rpm": 5, "budget_inr": 5})
    if made.status_code != 200:
        check("an evaluator team for the stream", False, made.status_code)
        return
    key = made.json()["api_key"]
    request = {
        "model": "auto",
        "stream": True,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Count from one to five in words."}],
    }
    started = time.perf_counter()
    first: float | None = None
    events: list[str] = []
    headers = {"Authorization": f"Bearer {key}"}
    with client.stream("POST", "/v1/chat/completions", json=request, headers=headers) as reply:
        check("stream is 200", reply.status_code == 200, reply.status_code)
        kind = reply.headers.get("content-type", "")
        check("stream is text/event-stream", kind.startswith("text/event-stream"), kind)
        check("stream is not buffered to a length", "content-length" not in reply.headers)
        for line in reply.iter_lines():
            if line.startswith("data: "):
                first = first or time.perf_counter()
                events.append(line[6:])
    total = time.perf_counter() - started
    check(
        "stream sends several events and ends with [DONE]",
        len(events) > 2 and events[-1] == "[DONE]",
        len(events),
    )
    if first is not None:
        # Information only: a fixture answers at once, so this cannot prove the proxy streams.
        early, late = (first - started) * 1000, total * 1000
        print(f"INFO  first event after {early:.0f} ms, last after {late:.0f} ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--hooks", choices=["on", "off", "any"], required=True)
    parser.add_argument(
        "--stream", action="store_true", help="one streamed request (paid in real mode)"
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if args.stream and args.hooks != "on":
        parser.error("--stream makes an evaluator team, so it needs --hooks on")

    check_transport(base)
    if failures and not base.startswith("https://"):
        print("A public deployment must be reached over https. Stopped.", flush=True)
        return 1
    try:
        with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
            check_service(client, base.startswith("https://"), args.hooks)
            if args.stream:
                check_stream(client)
    except httpx.HTTPError as error:
        check(f"{base} answers", False, type(error).__name__)
    print(f"{failures} check(s) failed" if failures else "Public checks passed", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
