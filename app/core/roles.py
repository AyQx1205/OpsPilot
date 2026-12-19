"""角色等级：全项目共享的单一事实来源。

REST 授权、策略引擎与 MCP 能力判定都需要同一套角色排序。放在 `app/core`
让这些模块不必相互依赖（尤其是 REST 层不再从 MCP guard 取常量）。
"""

from __future__ import annotations

from app.db.models.enums import UserRole

# 角色等级：高等级可以授予低等级的能力/权限码
ROLE_RANK: dict[UserRole, int] = {
    UserRole.OWNER: 3,
    UserRole.MAINTAINER: 2,
    UserRole.DEVELOPER: 1,
    UserRole.VIEWER: 0,
}


def role_at_least(role: UserRole, minimum: UserRole) -> bool:
    """role 是否不低于 minimum。"""
    return ROLE_RANK[role] >= ROLE_RANK[minimum]
