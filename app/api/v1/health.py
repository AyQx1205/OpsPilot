"""系统级接口：存活/就绪探针与服务元信息（阶段一唯一实现的接口）。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.api.deps import get_app_settings, get_database, get_redis_client
from app.core.config import Settings
from app.core.redis import RedisClient
from app.db.session import Database

router = APIRouter(tags=["system"])
meta_router = APIRouter(tags=["system"])

READY_TIMEOUT_SECONDS = 2.0


@router.get("/healthz", summary="存活探针（不依赖外部组件）")
async def healthz(settings: Annotated[Settings, Depends(get_app_settings)]) -> dict[str, str]:
    return {"status": "ok", "service": settings.app_name, "version": settings.app_version}


async def _probe(name: str, probe: Awaitable[bool]) -> tuple[str, str]:
    try:
        await asyncio.wait_for(probe, timeout=READY_TIMEOUT_SECONDS)
        return name, "ok"
    except TimeoutError:
        return name, "timeout"
    except Exception as exc:  # 探针不抛异常，把失败原因如实上报
        return name, type(exc).__name__


@router.get("/readyz", summary="就绪探针（PostgreSQL + Redis）")
async def readyz(
    response: Response,
    database: Annotated[Database, Depends(get_database)],
    redis_client: Annotated[RedisClient, Depends(get_redis_client)],
) -> dict[str, object]:
    checks = dict(
        await asyncio.gather(
            _probe("postgres", database.ping()),
            _probe("redis", redis_client.ping()),
        )
    )
    healthy = all(result == "ok" for result in checks.values())
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "degraded", "checks": checks}


@meta_router.get("/meta", summary="服务元信息")
async def meta(settings: Annotated[Settings, Depends(get_app_settings)]) -> dict[str, object]:
    return {
        "app": settings.app_name,
        "version": settings.app_version,
        "env": settings.app_env.value,
        "llm_mode": settings.llm_mode.value,
        "embedding_mode": settings.embedding_mode.value,
        "langfuse_enabled": settings.langfuse_enabled,
    }
