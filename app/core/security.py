"""身份与鉴权（阶段一为开发态简化方案）。

当前实现只做「可信身份头」解析：请求头 X-User-Id 视为已认证用户。
可通过 `ALLOW_HEADER_AUTH=false` 关闭该方案（docker 环境默认要求显式声明）；
生产环境需替换为 JWT/OIDC（见 README 安全说明）。
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from app.core.errors import BadRequestError, ForbiddenError, UnauthorizedError

USER_ID_HEADER = "X-User-Id"
ADMIN_TOKEN_HEADER = "X-Admin-Token"


@dataclass(frozen=True, slots=True)
class Principal:
    """一次请求的调用主体。"""

    user_id: int
    username: str | None = None
    is_admin: bool = False


def parse_principal(raw_user_id: str | None, *, allow_header_auth: bool = True) -> Principal:
    """把 X-User-Id 解析为 Principal，缺失、非法或方案关闭时抛 401/400。"""
    if not allow_header_auth:
        raise UnauthorizedError("当前环境未启用可信头身份，请接入真实鉴权")
    if raw_user_id is None or not raw_user_id.strip():
        raise UnauthorizedError(f"缺少 {USER_ID_HEADER} 请求头")
    value = raw_user_id.strip()
    try:
        user_id = int(value)
    except ValueError as exc:
        raise BadRequestError(f"{USER_ID_HEADER} 必须是整数") from exc
    if user_id <= 0:
        raise BadRequestError(f"{USER_ID_HEADER} 必须是正整数")
    return Principal(user_id=user_id)


def ensure_admin_token(provided: str | None, expected: str) -> None:
    """管理员接口的令牌校验：未配置令牌即关闭入口，比较使用恒定时间算法。"""
    if not provided or not expected:
        raise ForbiddenError("管理员令牌无效")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise ForbiddenError("管理员令牌无效")
