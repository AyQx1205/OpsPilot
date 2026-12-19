"""模拟系统管理接口：灌入种子数据、重置流程数据（默认不挂载）。

仅当 `DEMO_ADMIN_ENABLED=true` 且 APP_ENV 为 local/test 时才注册路由；
docker/正式部署完全不暴露这两个接口。两个操作都会改动项目/成员主数据，
因此统一失效只读缓存；成功操作在同一事务内追加 SYSTEM 审计。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_redis_client, get_session, require_admin
from app.core.redis import RedisClient
from app.db.models.audit import AuditLog
from app.db.models.enums import ActorType
from app.schemas.catalog import ResetResponse, SeedResponse
from app.services import cache_service
from app.services.seed_service import reset_workflow_data, seed_all

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
RedisDep = Annotated[RedisClient, Depends(get_redis_client)]


async def _record_admin_audit(
    session: AsyncSession, *, action: str, target_id: str, detail: dict[str, int]
) -> None:
    """与 seed/reset 同事务写审计：审计失败则整个操作回滚。

    detail 只记录非敏感计数与命令信息，绝不包含 Admin Token、请求头或环境配置。
    """
    session.add(
        AuditLog(
            actor_type=ActorType.SYSTEM,
            actor_id=None,
            action=action,
            target_type="admin",
            target_id=target_id,
            detail=detail,
        )
    )
    await session.flush()


@router.post("/seed", response_model=SeedResponse, summary="幂等灌入模拟系统种子数据")
async def seed(session: SessionDep, redis: RedisDep) -> SeedResponse:
    result = await seed_all(session)
    await _record_admin_audit(
        session, action="admin.seed.completed", target_id="seed", detail=result.as_dict()
    )
    await cache_service.invalidate_all(redis)
    return SeedResponse(created=result.as_dict())


@router.post("/reset", response_model=ResetResponse, summary="清空流程数据（保留主数据与审计）")
async def reset(session: SessionDep, redis: RedisDep) -> ResetResponse:
    result = await reset_workflow_data(session)
    await _record_admin_audit(
        session, action="admin.reset.completed", target_id="reset", detail=result.as_dict()
    )
    await cache_service.invalidate_all(redis)
    return ResetResponse(deleted=result.as_dict())
