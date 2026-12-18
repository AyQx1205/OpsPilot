"""FastAPI 依赖：配置、数据库、Redis、调用主体。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, cast

from fastapi import Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.core.redis import RedisClient
from app.core.security import (
    ADMIN_TOKEN_HEADER,
    USER_ID_HEADER,
    Principal,
    ensure_admin_token,
    parse_principal,
)
from app.db.models.users import User
from app.db.repositories.users import UserRepository
from app.db.session import Database
from app.schemas.common import PageParams


def get_app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_database(request: Request) -> Database:
    return cast(Database, request.app.state.database)


def get_redis_client(request: Request) -> RedisClient:
    return cast(RedisClient, request.app.state.redis)


async def get_session(
    database: Annotated[Database, Depends(get_database)],
) -> AsyncIterator[AsyncSession]:
    async with database.session() as session:
        yield session


def get_principal(
    settings: Annotated[Settings, Depends(get_app_settings)],
    x_user_id: Annotated[str | None, Header(alias=USER_ID_HEADER)] = None,
) -> Principal:
    """必须携带 X-User-Id 的接口使用；未启用可信头身份时拒绝。"""
    return parse_principal(x_user_id, allow_header_auth=settings.allow_header_auth)


def get_optional_principal(
    settings: Annotated[Settings, Depends(get_app_settings)],
    x_user_id: Annotated[str | None, Header(alias=USER_ID_HEADER)] = None,
) -> Principal | None:
    """公开接口使用：带了身份就解析，没带返回 None。"""
    if x_user_id is None or not x_user_id.strip():
        return None
    return parse_principal(x_user_id, allow_header_auth=settings.allow_header_auth)


def require_admin(
    settings: Annotated[Settings, Depends(get_app_settings)],
    x_admin_token: Annotated[str | None, Header(alias=ADMIN_TOKEN_HEADER)] = None,
) -> None:
    ensure_admin_token(x_admin_token, settings.admin_token.get_secret_value())


async def require_user(
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """在身份头基础上校验用户真实存在且启用（阶段二起生效）。"""
    user = await UserRepository(session).get(principal.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("用户不存在或已停用")
    return user


def pagination(
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)
