"""FastAPI 依赖：配置、数据库、Redis、调用主体。

认证模式由 `Settings.auth_mode` 决定，两种模式互斥：

- `oidc_jwt`：只读 `Authorization: Bearer`，`X-User-Id` **完全不参与**；
  JWT subject 通过 `users.external_subject` 映射到本地活跃用户；
- `dev_header`：只读 `X-User-Id`，且仅在 local/test 环境可用。

管理端 `X-Admin-Token` 是独立凭证，与上述两种模式都无关。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, cast

from fastapi import Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import AuthMode, Settings
from app.core.errors import ServiceUnavailableError, UnauthorizedError
from app.core.oidc import AuthUnavailable, TokenInvalid, get_verifier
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


def _bearer_token(authorization: str | None) -> str:
    """只接受 `Bearer <token>`；缺失或格式错误一律 401。"""
    if not authorization or not authorization.strip():
        raise UnauthorizedError("缺少 Bearer 令牌")
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise UnauthorizedError("Authorization 必须是 Bearer 令牌")
    return token.strip()


async def get_principal(
    settings: Annotated[Settings, Depends(get_app_settings)],
    request: Request,
) -> Principal:
    """按 AUTH_MODE 解析身份；两种模式之间绝不回退。"""
    if settings.auth_mode is AuthMode.DEV_HEADER:
        # 开发态模式只认可信头，不解析 Authorization
        return parse_principal(request.headers.get(USER_ID_HEADER))

    if settings.auth_mode is AuthMode.OIDC_JWT:
        # 生产模式只认 Bearer JWT，完全忽略 X-User-Id
        token = _bearer_token(request.headers.get("authorization"))
        try:
            claims = await get_verifier(settings).verify(token)
        except TokenInvalid as exc:
            raise UnauthorizedError("身份令牌无效") from exc
        except AuthUnavailable as exc:
            raise ServiceUnavailableError(
                "身份服务暂不可用，请稍后重试", code="AUTH_UNAVAILABLE"
            ) from exc
        return Principal(
            external_subject=str(claims["sub"]),
            auth_method="oidc_jwt",
            claims=claims,
        )

    # 配置缺失时 Settings 已拒绝启动；此处 fail-closed，避免静默放行
    raise UnauthorizedError("服务未配置认证模式")


def require_admin(
    settings: Annotated[Settings, Depends(get_app_settings)],
    x_admin_token: Annotated[str | None, Header(alias=ADMIN_TOKEN_HEADER)] = None,
) -> None:
    """管理端只接受 X-Admin-Token：JWT claims / owner 身份均不能替代。"""
    ensure_admin_token(x_admin_token, settings.admin_token.get_secret_value())


async def require_user(
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """把 Principal 映射到本地活跃用户；映射不到即 401。"""
    repository = UserRepository(session)
    if principal.external_subject is not None:
        user = await repository.get_by_external_subject(principal.external_subject)
        if user is None:
            raise UnauthorizedError("令牌主体未绑定本地用户")
    else:
        if principal.user_id is None:
            raise UnauthorizedError("缺少用户身份")
        user = await repository.get(principal.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("用户不存在或已停用")
    return user


def pagination(
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)
