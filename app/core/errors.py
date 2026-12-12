"""统一异常体系与全局异常处理。

对外错误响应固定为：
    {"code": "...", "message": "...", "request_id": "...", "details": {...}}
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import request_id_ctx

logger = logging.getLogger(__name__)


class AppError(Exception):
    """所有可预期的业务异常基类。"""

    default_code = "INTERNAL_ERROR"
    default_status = 500

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        self.code = code or self.default_code
        self.http_status = http_status or self.default_status
        self.message = message or self.code
        self.details: dict[str, object] = details or {}
        super().__init__(self.message)


class BadRequestError(AppError):
    default_code = "INVALID_ARGUMENT"
    default_status = 400


class UnauthorizedError(AppError):
    default_code = "UNAUTHORIZED"
    default_status = 401


class ForbiddenError(AppError):
    default_code = "FORBIDDEN"
    default_status = 403


class NotFoundError(AppError):
    default_code = "NOT_FOUND"
    default_status = 404


class ConflictError(AppError):
    default_code = "CONFLICT"
    default_status = 409


class ServiceUnavailableError(AppError):
    default_code = "SERVICE_UNAVAILABLE"
    default_status = 503


_HTTP_STATUS_CODE_MAP: dict[int, str] = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "INVALID_ARGUMENT",
    429: "RATE_LIMITED",
    503: "SERVICE_UNAVAILABLE",
}


def _resolve_request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    return request_id_ctx.get()


def error_response(
    request: Request,
    *,
    code: str,
    message: str,
    http_status: int,
    details: dict[str, object] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "code": code,
        "message": message,
        "request_id": _resolve_request_id(request),
    }
    if details:
        body["details"] = details
    return JSONResponse(status_code=http_status, content=body)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error_handler(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, AppError)
        logger.warning(
            "app.error",
            extra={"error_code": exc.code, "path": request.url.path, "status": exc.http_status},
        )
        return error_response(
            request,
            code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)
        errors = [
            {"loc": ".".join(str(part) for part in err.get("loc", ())), "msg": err.get("msg", "")}
            for err in exc.errors()
        ]
        return error_response(
            request,
            code="INVALID_ARGUMENT",
            message="请求参数校验失败",
            http_status=422,
            details={"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)
        code = _HTTP_STATUS_CODE_MAP.get(exc.status_code, "HTTP_ERROR")
        message = exc.detail if isinstance(exc.detail, str) else code
        return error_response(
            request, code=code, message=message, http_status=exc.status_code
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "app.unhandled",
            extra={"path": request.url.path, "method": request.method, "status": 500},
        )
        return error_response(
            request, code="INTERNAL_ERROR", message="服务内部错误", http_status=500
        )
