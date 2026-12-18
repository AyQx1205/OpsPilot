"""OIDC JWT 资源服务器：验签、claims 校验与 JWKS 缓存。

设计要点：
1. 只信任本地配置的 `OIDC_JWKS_URL`；token 头里的 `jku` / `x5u` / `jwk` 一律忽略
   （从不据此取 key），避免攻击者指定公钥来源。
2. 算法强制非对称白名单（RS/ES/PS），拒绝 `none` 与 HS*（防止公钥当 HMAC 密钥用）。
3. 校验签名、`iss`、`aud`、`exp`、`sub` 与 `kid`；`nbf` 可选，存在时必须为整数并校验
   （缺失 nbf 的标准 access token 仍然有效）；`iat` 只做参考。
4. JWKS 缓存带 TTL；遇到未知 `kid` 时**单次**强制刷新，并用冷却时间限制刷新频率。
   缓存未过期时 IdP 不可用可继续使用缓存 key；TTL 已过期且刷新失败时抛
   `AuthUnavailable`（由 API 映射为 503），**不使用过期公钥**，也不回退 Header。
5. 令牌内容不写日志：异常消息只包含错误类别，不包含 token 或 claims。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import jwt

from app.core.config import ASYMMETRIC_ALGORITHMS, Settings

logger = logging.getLogger(__name__)

# 拉取 JWKS 的函数签名：返回 JWKS 字典（{"keys": [...]}）
JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]


class AuthError(Exception):
    """认证失败的基类；`code` 用于 API 映射。"""

    code = "UNAUTHORIZED"


class TokenInvalid(AuthError):
    """JWT 缺失、格式错误、签名无效或 claims 不合法（→ 401）。"""

    code = "UNAUTHORIZED"


class AuthUnavailable(AuthError):
    """IdP/JWKS 不可用且本地没有可用 key（→ 503）。"""

    code = "AUTH_UNAVAILABLE"


class JwksCache:
    """JWKS 缓存：TTL + 未知 kid 单次强制刷新 + 刷新冷却 + key rotation。"""

    def __init__(
        self,
        *,
        jwks_url: str,
        ttl_seconds: int,
        refresh_cooldown_seconds: int,
        timeout_seconds: float,
        fetcher: JwksFetcher | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = jwks_url
        self._ttl = ttl_seconds
        self._cooldown = refresh_cooldown_seconds
        self._timeout = timeout_seconds
        self._fetch = fetcher or self._fetch_http
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._last_forced_refresh: float | None = None
        self._lock = asyncio.Lock()

    @property
    def key_count(self) -> int:
        return len(self._keys)

    async def _fetch_http(self) -> dict[str, Any]:
        try:
            # httpx 默认验证 TLS 证书且不跟随重定向；这里显式固定，避免被改成不安全行为
            async with httpx.AsyncClient(
                timeout=self._timeout,
                verify=True,
                follow_redirects=False,
            ) as client:
                response = await client.get(self._url)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # 网络/HTTP/JSON 统一视为 IdP 不可用
            raise AuthUnavailable("JWKS 获取失败") from exc
        return payload if isinstance(payload, dict) else {}

    def _parse(self, document: dict[str, Any]) -> dict[str, Any]:
        """把 JWKS 解析为 {kid: key}；忽略无 kid 的 key。"""
        keys: dict[str, Any] = {}
        for item in document.get("keys") or []:
            if not isinstance(item, dict):
                continue
            kid = item.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            try:
                jwk = jwt.PyJWK(item)
            except Exception:  # 单条坏 key 不影响其余 key
                continue
            keys[kid] = jwk.key
        return keys

    async def _refresh(self) -> bool:
        """拉取并替换缓存；失败时保留旧缓存并返回 False。"""
        try:
            document = await self._fetch()
        except AuthUnavailable:
            logger.warning("auth.jwks_unavailable", extra={"event": "auth"})
            return False
        except Exception:
            logger.warning("auth.jwks_unavailable", extra={"event": "auth"})
            return False
        parsed = self._parse(document)
        if not parsed:
            logger.warning("auth.jwks_empty", extra={"event": "auth"})
            return False
        self._keys = parsed
        self._fetched_at = self._clock()
        return True

    def _is_stale(self) -> bool:
        return self._fetched_at is None or self._clock() - self._fetched_at >= self._ttl

    def _cooldown_active(self) -> bool:
        if self._last_forced_refresh is None or self._cooldown <= 0:
            return False
        return self._clock() - self._last_forced_refresh < self._cooldown

    async def get_key(self, kid: str) -> Any:
        """返回 kid 对应的公钥；未知 kid 触发一次受冷却限制的刷新。"""
        async with self._lock:
            # TTL 过期（或从未加载）：刷新失败时不能继续使用过期公钥
            if self._is_stale() and not await self._refresh():
                raise AuthUnavailable("身份服务不可用")
            key = self._keys.get(kid)
            if key is not None:
                return key

            # 未知 kid：可能是 key rotation，强制刷新一次，但受冷却限制
            if self._cooldown_active():
                raise TokenInvalid("未知的签名密钥")
            self._last_forced_refresh = self._clock()
            if await self._refresh():
                key = self._keys.get(kid)
                if key is not None:
                    return key
            if not self._keys:
                raise AuthUnavailable("身份服务不可用")
            raise TokenInvalid("未知的签名密钥")

    def invalidate(self) -> None:
        """清空缓存（测试或紧急轮换时使用）。"""
        self._keys = {}
        self._fetched_at = None
        self._last_forced_refresh = None


class JwtVerifier:
    """校验 OIDC access token，返回已验签的 claims。"""

    # nbf 不是必需 claim：存在时由 PyJWT 校验，缺失时不阻断标准 access token
    _REQUIRED_CLAIMS = ("exp", "sub", "iss", "aud")

    def __init__(self, settings: Settings, *, cache: JwksCache | None = None) -> None:
        if not settings.uses_oidc:
            raise ValueError("仅在 AUTH_MODE=oidc_jwt 时构造 JwtVerifier")
        self._issuer = settings.oidc_issuer
        self._audience = settings.oidc_audience
        self._algorithms = settings.oidc_algorithm_list
        self._leeway = settings.oidc_leeway_seconds
        self._cache = cache or JwksCache(
            jwks_url=settings.oidc_jwks_url,
            ttl_seconds=settings.oidc_jwks_ttl_seconds,
            refresh_cooldown_seconds=settings.oidc_jwks_refresh_cooldown_seconds,
            timeout_seconds=settings.oidc_http_timeout_seconds,
        )

    @property
    def cache(self) -> JwksCache:
        return self._cache

    def _header(self, token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise TokenInvalid("令牌格式无效") from exc
        if not isinstance(header, dict):
            raise TokenInvalid("令牌格式无效")
        return header

    async def verify(self, token: str) -> dict[str, Any]:
        header = self._header(token)
        algorithm = str(header.get("alg") or "")
        if algorithm not in self._algorithms or algorithm not in ASYMMETRIC_ALGORITHMS:
            raise TokenInvalid("不支持的签名算法")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise TokenInvalid("令牌缺少签名密钥标识")

        # 忽略 token 提供的 jku/x5u：只使用本地配置的 JWKS 中的公钥
        key = await self._cache.get_key(kid.strip())
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[algorithm],
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": list(self._REQUIRED_CLAIMS)},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenInvalid("令牌已过期") from exc
        except jwt.ImmatureSignatureError as exc:
            raise TokenInvalid("令牌尚未生效") from exc
        except jwt.InvalidAudienceError as exc:
            raise TokenInvalid("令牌 audience 不匹配") from exc
        except jwt.InvalidIssuerError as exc:
            raise TokenInvalid("令牌 issuer 不匹配") from exc
        except jwt.PyJWTError as exc:
            raise TokenInvalid("令牌校验失败") from exc

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise TokenInvalid("令牌缺少有效 sub")
        if len(subject) > 255:
            raise TokenInvalid("令牌 sub 过长")
        # nbf 可选；存在时必须是整数时间戳（拒绝 float/bool 等非法类型）
        if "nbf" in claims and (
            isinstance(claims["nbf"], bool)
            or not isinstance(claims["nbf"], int)
        ):
            raise TokenInvalid("令牌 nbf 类型无效")
        claims["sub"] = subject.strip()
        return claims


_verifiers: dict[tuple[Any, ...], JwtVerifier] = {}


def _verifier_key(settings: Settings) -> tuple[Any, ...]:
    return (
        settings.oidc_issuer,
        settings.oidc_audience,
        settings.oidc_jwks_url,
        settings.oidc_algorithms,
        settings.oidc_jwks_ttl_seconds,
        settings.oidc_jwks_refresh_cooldown_seconds,
        settings.oidc_http_timeout_seconds,
        settings.oidc_leeway_seconds,
    )


def get_verifier(settings: Settings) -> JwtVerifier:
    """按 OIDC 配置复用验签器（JWKS 缓存在进程内共享）。"""
    key = _verifier_key(settings)
    verifier = _verifiers.get(key)
    if verifier is None:
        verifier = JwtVerifier(settings)
        _verifiers[key] = verifier
    return verifier


def reset_verifiers() -> None:
    """清空进程内验签器缓存（测试用）。"""
    _verifiers.clear()
