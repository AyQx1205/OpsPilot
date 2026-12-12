"""模拟系统管理接口：灌入种子数据、重置流程数据。

两个操作都会改动项目/成员主数据，因此统一失效只读缓存。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_redis_client, get_session, require_admin
from app.core.redis import RedisClient
from app.schemas.catalog import ResetResponse, SeedResponse
from app.services import cache_service
from app.services.seed_service import reset_workflow_data, seed_all

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
RedisDep = Annotated[RedisClient, Depends(get_redis_client)]


@router.post("/seed", response_model=SeedResponse, summary="幂等灌入模拟系统种子数据")
async def seed(session: SessionDep, redis: RedisDep) -> SeedResponse:
    result = await seed_all(session)
    await cache_service.invalidate_all(redis)
    return SeedResponse(created=result.as_dict())


@router.post("/reset", response_model=ResetResponse, summary="清空流程与审计数据（保留主数据）")
async def reset(session: SessionDep, redis: RedisDep) -> ResetResponse:
    result = await reset_workflow_data(session)
    await cache_service.invalidate_all(redis)
    return ResetResponse(deleted=result.as_dict())
