"""Who may use /api/admin/*: a caller with the admin token, or a browser that signed in with it.

Signing in exchanges the token for a random session in an HttpOnly cookie, so page scripts never
hold a credential after that. Only the session's hash is stored.
"""

import hashlib
import hmac
import secrets
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import delete, select

from shared.config import ControlSettings, Environment
from shared.dependencies import Dependencies
from shared.models import AdminSession
from shared.service import get_dependencies

COOKIE = "tomato_session"
PATH = "/api/admin"
LIFETIME = timedelta(hours=8)
# Other sites cannot add this header without a CORS permission that this API never gives.
CONSOLE_HEADER = "X-Tomato-Console"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# All the metrics reader may do: read aggregate metrics, and ask which role it has.
READER_PATHS = (f"{PATH}/metrics/", f"{PATH}/role")

_actor: ContextVar[str] = ContextVar("actor", default="admin")
Role = Literal["admin", "console", "read-only console", "metrics reader"]
_role: ContextVar[Role] = ContextVar("role", default="admin")
Deps = Annotated[Dependencies, Depends(get_dependencies)]


def actor() -> str:
    """For the audit trail. The name is what the person typed at sign-in, and is not verified."""
    return _actor.get()


def role() -> Role:
    """Which kind of credential this request came with."""
    return _role.get()


def _reader_may(request: Request) -> bool:
    path = request.url.path
    return request.method == "GET" and (path == READER_PATHS[1] or path.startswith(READER_PATHS[0]))


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: SecretStr = Field(min_length=1, max_length=500)
    name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[\w .'-]+$"
        ),
    ] = Field(default="admin", description="Shown in the audit trail")
    read_only: bool = False


class SessionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    read_only: bool
    expires_at: datetime


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "replace")).digest()


def _session_hash(admin: bytes, token: str) -> bytes:
    """Depends on the admin token as well, so changing that ends every session."""
    return hmac.digest(admin, token.encode("utf-8", "replace"), "sha256")


async def _find(request: Request, deps: Dependencies, admin: bytes) -> AdminSession | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    async with deps.sessions() as session:
        found: AdminSession | None = await session.scalar(
            select(AdminSession).where(
                AdminSession.token_hash == _session_hash(admin, token),
                AdminSession.expires_at > datetime.now(UTC),
            )
        )
        return found


def _from_console(request: Request) -> None:
    if CONSOLE_HEADER not in request.headers:
        raise HTTPException(403, f"Browser requests need the {CONSOLE_HEADER} header")


def _refused() -> HTTPException:
    return HTTPException(
        401, "A valid admin token is required", headers={"WWW-Authenticate": "Bearer"}
    )


def create_admin_check(settings: ControlSettings) -> Callable[..., Awaitable[None]]:
    expected = _digest(settings.admin_token.get_secret_value())
    token = settings.metrics_reader_token
    reader = _digest(token.get_secret_value()) if token else None
    bearer = HTTPBearer(auto_error=False)

    async def require_admin(
        request: Request,
        deps: Deps,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        # A wrong token is refused even if the browser also sent a good cookie.
        if credentials is not None or "authorization" in request.headers:
            given = _digest(credentials.credentials) if credentials else b""
            if reader is not None and hmac.compare_digest(given, reader):
                if not _reader_may(request):
                    raise HTTPException(403, "The metrics reader can only read metrics")
                _actor.set("metrics reader")
                _role.set("metrics reader")
                return
            if credentials is None or not hmac.compare_digest(given, expected):
                raise _refused()
            _actor.set("admin")
            _role.set("admin")
            return
        session = await _find(request, deps, expected)
        if session is None:
            raise _refused()
        if request.method not in SAFE_METHODS:
            _from_console(request)
            if session.read_only:
                raise HTTPException(403, "This session is read-only")
        _actor.set(f"{session.name} (console)")
        _role.set("read-only console" if session.read_only else "console")

    return require_admin


def create_session_router(settings: ControlSettings) -> APIRouter:
    """Outside the admin check, because signing in is how to pass it."""
    router = APIRouter(prefix=f"{PATH}/session")
    expected = _digest(settings.admin_token.get_secret_value())
    deployed = settings.env in (Environment.EVALUATOR, Environment.PRODUCTION)

    @router.post("", status_code=201)
    async def sign_in(
        body: SignIn, request: Request, response: Response, deps: Deps
    ) -> SessionView:
        response.headers["Cache-Control"] = "no-store"
        _from_console(request)
        if not hmac.compare_digest(_digest(body.token.get_secret_value()), expected):
            raise HTTPException(401, "That is not the admin token")
        now, token = datetime.now(UTC), secrets.token_urlsafe(32)
        row = AdminSession(
            id=uuid.uuid4(),
            token_hash=_session_hash(expected, token),
            name=body.name,
            read_only=body.read_only,
            expires_at=now + LIFETIME,
        )
        async with deps.sessions.begin() as session:
            await session.execute(delete(AdminSession).where(AdminSession.expires_at <= now))
            session.add(row)
        response.set_cookie(
            COOKIE,
            token,
            max_age=int(LIFETIME.total_seconds()),
            path=PATH,
            httponly=True,
            samesite="strict",
            secure=deployed or request.headers.get("x-forwarded-proto") == "https",
        )
        return SessionView(name=body.name, read_only=body.read_only, expires_at=row.expires_at)

    @router.get("")
    async def read(request: Request, response: Response, deps: Deps) -> SessionView | None:
        """null when nobody is signed in."""
        response.headers["Cache-Control"] = "no-store"
        session = await _find(request, deps, expected)
        return SessionView.model_validate(session) if session else None

    @router.delete("", status_code=204)
    async def sign_out(request: Request, response: Response, deps: Deps) -> None:
        _from_console(request)
        if token := request.cookies.get(COOKIE):
            async with deps.sessions.begin() as session:
                await session.execute(
                    delete(AdminSession).where(
                        AdminSession.token_hash == _session_hash(expected, token)
                    )
                )
        response.delete_cookie(COOKIE, path=PATH, httponly=True, samesite="strict")

    return router
