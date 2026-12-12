"""身份与鉴权（阶段一为开发态简化方案）。

当前实现只做「可信身份头」解析：请求头 X-User-Id 视为已认证用户。
阶段二接入 users 表后，会在此处补充"用户存在且启用"的校验；
生产环境需替换为 JWT/OIDC（见 README 安全说明）。
"""

from __future__ import annotations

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


def parse_principal(raw_user_id: str | None) -> Principal:
    """把 X-User-Id 解析为 Principal，缺失或非法时抛 401/400。"""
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
    """管理员接口的令牌校验。"""
    if not provided or provided != expected:
        raise ForbiddenError("管理员令牌无效")
