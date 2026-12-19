"""身份与鉴权。

REST 认证由 `AUTH_MODE` 决定，两种模式互斥、互不回退：

- `oidc_jwt`：Bearer JWT 由 `app.core.oidc` 验签，`X-User-Id` 完全不参与；
- `dev_header`：只接受可信头 `X-User-Id`，且仅限 local/test 环境显式启用。

管理端 `X-Admin-Token` 是**独立**凭证，不接受 JWT claims、项目 owner 或普通用户身份。
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Any

from app.core.errors import BadRequestError, ForbiddenError, UnauthorizedError

USER_ID_HEADER = "X-User-Id"
ADMIN_TOKEN_HEADER = "X-Admin-Token"
AUTHORIZATION_HEADER = "Authorization"


@dataclass(frozen=True, slots=True)
class Principal:
    """一次请求的调用主体（来自 JWT 或开发态可信头）。"""

    # dev_header 模式直接给出本地用户 id；oidc_jwt 模式先给出 external_subject
    user_id: int | None = None
    external_subject: str | None = None
    auth_method: str = "dev_header"
    claims: dict[str, Any] = field(default_factory=dict)


def parse_principal(raw_user_id: str | None) -> Principal:
    """可信头模式的解析：缺失、非法时抛 401/400；空值不视为已认证。"""
    if raw_user_id is None or not raw_user_id.strip():
        raise UnauthorizedError(f"缺少 {USER_ID_HEADER} 请求头")
    value = raw_user_id.strip()
    try:
        user_id = int(value)
    except ValueError as exc:
        raise BadRequestError(f"{USER_ID_HEADER} 必须是整数") from exc
    if user_id <= 0:
        raise BadRequestError(f"{USER_ID_HEADER} 必须是正整数")
    return Principal(user_id=user_id, auth_method="dev_header")


def ensure_admin_token(provided: str | None, expected: str) -> None:
    """管理员接口的令牌校验：未配置令牌即关闭入口，比较使用恒定时间算法。"""
    if not provided or not expected:
        raise ForbiddenError("管理员令牌无效")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise ForbiddenError("管理员令牌无效")
