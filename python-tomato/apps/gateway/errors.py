"""Errors in the shape OpenAI clients expect. Messages never include request content."""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        type_: str = "invalid_request_error",
        param: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.type = type_
        self.param = param
        self.headers = headers

    def body(self) -> dict[str, str | None]:
        return {
            "message": self.message,
            "type": self.type,
            "param": self.param,
            "code": self.code,
        }

    def response(self) -> JSONResponse:
        return JSONResponse({"error": self.body()}, self.status, self.headers)


def invalid_api_key() -> GatewayError:
    """One answer for missing, unknown, revoked and expired keys, so none can be told apart."""
    return GatewayError(
        401,
        "invalid_api_key",
        "Missing or invalid API key. Send it as: Authorization: Bearer <team_api_key>",
        headers={"WWW-Authenticate": "Bearer"},
    )


def temporarily_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "service_unavailable",
        "The gateway can't check API keys right now. Try again shortly.",
        type_="server_error",
        headers={"Retry-After": "1"},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def on_gateway_error(request: Request, error: GatewayError) -> JSONResponse:
        request.state.error_code = error.code  # for the trace
        return error.response()

    @app.exception_handler(RequestValidationError)
    async def on_invalid_body(_: Request, error: RequestValidationError) -> JSONResponse:
        """In OpenAI's shape, like every other refusal on /v1. Names the field, never its value."""
        first = error.errors()[0] if error.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ())[1:]) or None
        message = f"{where}: {first.get('msg', 'invalid')}" if where else "The body is not valid."
        return GatewayError(400, "invalid_value", message, param=where).response()

    @app.exception_handler(HTTPException)
    async def on_http_error(_: Request, error: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        headers = dict(error.headers) if error.headers else None
        return GatewayError(error.status_code, code, str(error.detail), headers=headers).response()

    @app.exception_handler(Exception)
    async def on_unexpected_error(request: Request, error: Exception) -> JSONResponse:
        log.error("unhandled_error", exc_info=error)
        return GatewayError(
            500,
            "internal_error",
            "The gateway hit an unexpected error.",
            type_="server_error",
            # This answer is sent from outside the layer that adds the id to all others.
            headers={"X-Request-Id": request.state.request_id},
        ).response()
