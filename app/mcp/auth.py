"""MCP 用户身份令牌：主应用签发，MCP Server 独立验签。

设计要点：
1. 服务身份与用户身份分离：传输层 `MCP_SERVICE_TOKEN` 只证明调用方是
   OpsPilot 主应用/Worker；本模块的令牌证明"具体哪个用户"。
2. 仅使用标准库 `hmac/hashlib/base64/json`，不引入 JWT/OIDC 依赖。
3. 令牌绑定 `tool`，读工具的令牌不能用于写工具；`iat/exp` 默认 5 分钟。
4. `jti` 只用于追踪与未来可能的拒绝名单，**不做一次性防重放**：
   MCP 客户端存在连接重试、Agent 存在幂等重试，一次性 nonce 会误伤正常重试；
   写操作的重复执行已由幂等键、申请单消费与审批绑定共同约束。
5. 错误信息不包含令牌原文；审计/日志侧由调用方负责剔除 `actor_token`。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core import clock
from app.core.ids import canonical_json

TOKEN_VERSION = "v1"
TOKEN_ISSUER = "opspilot-api"
TOKEN_AUDIENCE = "opspilot-mcp"
DEFAULT_TOKEN_TTL_SECONDS = 300
MAX_TOKEN_TTL_SECONDS = 3600
# 允许的签发时间偏差（处理调用方与 MCP 节点之间的轻微时钟漂移）
CLOCK_SKEW_SECONDS = 5

# 开发/测试默认密钥；docker 环境由配置校验强制要求非默认值
DEV_USER_TOKEN_SECRET = "dev-mcp-user-secret"

_REQUIRED_CLAIMS = ("sub", "tool", "iat", "exp", "jti", "aud", "iss")


class UserTokenError(Exception):
    """用户令牌无效；`code` 直接映射到 MCP 错误码。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class UserTokenClaims:
    user_id: int
    tool: str
    jti: str
    issued_at: int
    expires_at: int


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(body: str, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return _b64encode(digest)


def mint_user_token(
    user_id: int,
    *,
    tool: str,
    secret: str,
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    now: datetime | None = None,
) -> str:
    """签发一枚短期用户令牌；`tool` 为本次调用的工具名。"""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise ValueError("user_id 必须是正整数")
    if not tool:
        raise ValueError("tool 不能为空")
    if not secret:
        raise ValueError("缺少用户令牌签名密钥")
    if not 1 <= int(ttl_seconds) <= MAX_TOKEN_TTL_SECONDS:
        raise ValueError(f"ttl_seconds 必须在 1..{MAX_TOKEN_TTL_SECONDS} 之间")

    issued = now or clock.now()
    if issued.tzinfo is None:
        issued = issued.replace(tzinfo=UTC)
    payload: dict[str, Any] = {
        "sub": int(user_id),
        "tool": str(tool),
        "iat": int(issued.timestamp()),
        "exp": int((issued + timedelta(seconds=int(ttl_seconds))).timestamp()),
        "jti": uuid.uuid4().hex,
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
    }
    body = _b64encode(canonical_json(payload).encode("utf-8"))
    return f"{TOKEN_VERSION}.{body}.{_sign(body, secret)}"


def verify_user_token(
    token: str,
    *,
    tool: str,
    secret: str,
    now: datetime | None = None,
    leeway_seconds: int = CLOCK_SKEW_SECONDS,
) -> UserTokenClaims:
    """验签并校验 claims；失败抛 `UserTokenError`，不泄露令牌内容。"""
    if not token or not isinstance(token, str):
        raise UserTokenError("UNAUTHORIZED", "缺少用户身份令牌")
    if not secret:
        raise UserTokenError("UNAUTHORIZED", "MCP 未配置用户令牌签名密钥")

    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_VERSION:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌格式无效")
    body, provided_signature = parts[1], parts[2]
    expected_signature = _sign(body, secret)
    if not hmac.compare_digest(provided_signature, expected_signature):
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌签名无效")

    try:
        payload = json.loads(_b64decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌内容无效") from exc
    if not isinstance(payload, dict) or not all(name in payload for name in _REQUIRED_CLAIMS):
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌缺少必要字段")
    if payload.get("iss") != TOKEN_ISSUER or payload.get("aud") != TOKEN_AUDIENCE:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌的签发方或目标服务不匹配")
    if payload.get("tool") != tool:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌与本次工具调用不匹配")

    user_id = payload.get("sub")
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌的用户标识无效")
    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌的唯一标识无效")
    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    if (
        not isinstance(issued_at, int)
        or isinstance(issued_at, bool)
        or not isinstance(expires_at, int)
        or isinstance(expires_at, bool)
    ):
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌的时间字段无效")
    if expires_at <= issued_at or expires_at - issued_at > MAX_TOKEN_TTL_SECONDS:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌的有效期不合法")

    current = now or clock.now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    current_ts = int(current.timestamp())
    if issued_at > current_ts + leeway_seconds:
        raise UserTokenError("UNAUTHORIZED", "用户身份令牌尚未生效")
    if expires_at <= current_ts:
        raise UserTokenError("TOKEN_EXPIRED", "用户身份令牌已过期")

    return UserTokenClaims(
        user_id=user_id,
        tool=str(payload["tool"]),
        jti=jti,
        issued_at=issued_at,
        expires_at=expires_at,
    )
