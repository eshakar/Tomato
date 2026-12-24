"""Posting a spend alert to a team's webhook, without letting the address reach inside.

A team types the address, so it is treated as hostile: `https` only, no user name or password,
and every address the host resolves to must be public. Tomato's own containers, the cloud
metadata address and private networks are all refused. The request then goes to the address
that was checked, with the host name only for `Host` and TLS, so a second DNS answer cannot
send it somewhere else. Redirects are not followed and at most 4 KB of the answer is read.

`allow_private` (TOMATO_WEBHOOK_ALLOW_PRIVATE, local runs only) also accepts `http` and private
addresses, for a receiver on the same machine.

The result of a post is a short text for `spend_alerts.last_result`: a status code or the kind
of failure. Never the answer's body.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[Address]]]
MAX_ANSWER_BYTES = 4096
MAX_URL_LENGTH = 2000


class RefusedAddress(ValueError):
    """The webhook address cannot be used. The message says why, in plain words."""


@dataclass(frozen=True)
class CheckedAddress:
    url: str
    host: str
    port: int
    ip: Address


async def system_resolve(host: str, port: int) -> list[Address]:
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []
    return [ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in found]


def _public(ip: Address) -> bool:
    return ip.is_global and not ip.is_multicast


async def check_address(
    url: str, *, allow_private: bool, resolve: Resolver = system_resolve
) -> CheckedAddress:
    if len(url) > MAX_URL_LENGTH:
        raise RefusedAddress(f"The webhook address can be at most {MAX_URL_LENGTH} characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise RefusedAddress("The webhook address is not a valid web address") from None
    schemes = {"https", "http"} if allow_private else {"https"}
    if parts.scheme not in schemes:
        raise RefusedAddress("The webhook address must start with https://")
    if parts.username is not None or parts.password is not None:
        raise RefusedAddress("The webhook address cannot hold a user name or password")
    host = parts.hostname
    if not host:
        raise RefusedAddress("The webhook address has no host name")
    port = port or (443 if parts.scheme == "https" else 80)
    try:
        addresses: list[Address] = [ipaddress.ip_address(host)]
    except ValueError:
        addresses = await resolve(host, port)
    if not addresses:
        raise RefusedAddress(f"The webhook host {host} could not be found")
    if not allow_private and not all(_public(ip) for ip in addresses):
        raise RefusedAddress(
            f"The webhook host {host} points to a private or reserved address. Use a public address"
        )
    return CheckedAddress(url=url, host=host, port=port, ip=addresses[0])


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """What the receiver recomputes: HMAC-SHA256 of "<timestamp>.<body>" with the secret."""
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def new_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def _pinned(address: CheckedAddress) -> tuple[str, str]:
    """The URL with the checked address in place of the host, and the Host header."""
    parts = urlsplit(address.url)
    ip = f"[{address.ip}]" if address.ip.version == 6 else str(address.ip)
    default = 443 if parts.scheme == "https" else 80
    netloc = ip if address.port == default else f"{ip}:{address.port}"
    host = address.host if address.port == default else f"{address.host}:{address.port}"
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, "")), host


async def _send(
    address: CheckedAddress, body: bytes, headers: dict[str, str], seconds: float
) -> str:
    url, host = _pinned(address)
    extensions = {"sni_hostname": address.host} if url.startswith("https:") else {}
    sent = {"Content-Type": "application/json", "User-Agent": "Tomato-Alerts/1"} | headers
    sent["Host"] = host
    async with httpx.AsyncClient(follow_redirects=False, timeout=seconds, trust_env=False) as http:
        request = http.build_request("POST", url, content=body, headers=sent, extensions=extensions)
        response = await http.send(request, stream=True)
        try:
            read = 0
            async for chunk in response.aiter_raw():
                read += len(chunk)
                if read >= MAX_ANSWER_BYTES:
                    break
        finally:
            await response.aclose()
    if response.is_redirect:
        return f"redirect {response.status_code}"
    return str(response.status_code)


async def post(
    address: CheckedAddress, body: bytes, headers: dict[str, str], *, seconds: float = 5
) -> str:
    """Posts once. Returns the status code as text, or the kind of failure. Never raises for
    the network or the receiver."""
    try:
        async with asyncio.timeout(seconds * 2):  # a trickling answer cannot hold it longer
            return await _send(address, body, headers, seconds)
    except (TimeoutError, httpx.TimeoutException):
        return "timeout"
    except httpx.ConnectError as error:
        return "tls" if "SSL" in type(error.__cause__).__name__ else "unreachable"
    except httpx.HTTPError:
        return "network error"
