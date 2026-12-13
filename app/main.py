"""应用入口。

使用应用工厂：`uvicorn app.main:create_app --factory`。
这样测试可以传入独立配置构造应用，不会在 import 阶段强制读取环境变量。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.api.router import build_api_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import bind_request_id, configure_logging, reset_request_id
from app.core.redis import RedisClient
from app.db.session import Database

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-Id"
PROBE_TIMEOUT_SECONDS = 2.0


class RequestContextMiddleware(BaseHTTPMiddleware):
    """为每个请求生成 request_id，写入上下文与响应头，并输出访问日志。"""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid4().hex
        request.state.request_id = request_id
        token = bind_request_id(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.error(
                "request.failed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            reset_request_id(token)
            raise
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "request.completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        reset_request_id(token)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    database = Database(settings)
    redis_client = RedisClient(settings)
    app.state.database = database
    app.state.redis = redis_client

    # 依赖不可用时只告警不阻断启动：/healthz 仍需可用，/readyz 会如实上报
    for name, probe in (("postgres", database.ping), ("redis", redis_client.ping)):
        try:
            await asyncio.wait_for(probe(), timeout=PROBE_TIMEOUT_SECONDS)
            logger.info("dependency.ready", extra={"event": name})
        except Exception as exc:
            logger.warning(
                "dependency.unavailable",
                extra={"event": name, "error_code": type(exc).__name__},
            )

    try:
        yield
    finally:
        await redis_client.close()
        await database.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    configure_logging(resolved)
    if resolved.debug:
        # FastAPI debug=True 会用调试页绕过统一异常处理器，安全上不可接受
        logger.warning("app.debug_ignored", extra={"event": "config", "config": "DEBUG"})

    application = FastAPI(
        title=f"{resolved.app_name} API",
        description="基于 LangGraph 与 MCP 的智能 DevOps 自动化运维 Agent 平台",
        version=resolved.app_version,
        debug=False,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )
    application.state.settings = resolved
    application.add_middleware(RequestContextMiddleware)
    register_exception_handlers(application)
    application.include_router(build_api_router(resolved))
    return application
