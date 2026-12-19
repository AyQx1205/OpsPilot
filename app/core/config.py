"""统一配置中心。

所有配置项来自环境变量（本地可放在 .env）。必填项缺失或凭证太弱时
`get_settings()` 会抛错并指明变量名，服务直接启动失败，避免带着错误配置跑起来。

连接配置以组件变量为准（POSTGRES_* / REDIS_*），原始密码通过 SQLAlchemy URL /
percent-encoding 在运行时拼装，避免密码里的 `@ : / ? # %` 破坏连接串。
`DATABASE_URL` / `REDIS_URL` 仅作为兼容覆盖入口：一旦显式提供则必须以完整
URL 形式给出，且其中的密码同样要满足强校验（直接 URL 需自行 percent-encode）。

五类凭证（ADMIN_TOKEN / MCP_SERVICE_TOKEN / MCP_USER_TOKEN_SECRET /
POSTGRES_PASSWORD / REDIS_PASSWORD）在任何环境都强制强校验，没有开发默认值、
也没有测试环境自动注入的弱令牌。凭证字段使用 `SecretStr`，只有真正建立连接或
比较身份时才取值，不会进入 repr、异常消息或健康响应。
"""

from __future__ import annotations

import logging
from enum import StrEnum
from functools import lru_cache
from urllib.parse import quote, unquote, urlsplit

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL as SQLAlchemyURL
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.mcp.auth import DEFAULT_TOKEN_TTL_SECONDS

logger = logging.getLogger(__name__)

# 凭证强度基线（与 README / 安全边界文档保持一致）：
# 至少 32 位、至少 8 种不同字符、不含空白或控制字符、不等于历史默认值，
# 也不匹配常见可猜测模式。不强制大小写/符号组合：hex、base64、URL-safe
# 随机 token 只要满足长度与字符分布即可通过。
MIN_SECRET_LENGTH = 32
MIN_SECRET_UNIQUE_CHARS = 8
# 历史默认值与常见弱口令（比较时统一转小写）
WEAK_SECRETS: frozenset[str] = frozenset(
    {
        "dev-admin-token",
        "dev-mcp-token",
        "dev-mcp-user-secret",
        "opspilot",
        "minioadmin",
        "password",
        "password123",
        "password12345678",
        "abcdefghijklmnop",
        "admin-token-2026!",
        "changeme",
        "change-me",
        "secret",
        "admin",
        "test",
        "example",
        "default",
        "1234567890",
    }
)
WEAK_SECRET_PREFIXES: tuple[str, ...] = (
    "dev-",
    "dev_",
    "change-me",
    "changeme",
    "example",
    "sample",
    "placeholder",
    "your-",
    "admin-",
    "secret-",
    "password-",
)
# 出现在任意位置都视为“明显可猜测”：口令词、品牌词、占位词
WEAK_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "admin",
    "secret",
    "changeme",
    "change-me",
    "qwerty",
    "asdf",
    "letmein",
    "welcome",
    "example",
    "sample",
    "default",
    "placeholder",
    "opspilot",
    "minioadmin",
    "dev-token",
    "test-token",
)
# 连续升/降序字符达到 6 个即拒绝（如 abcdef / 123456 / 654321）
MIN_SEQUENTIAL_RUN = 6
# 相邻重复片段达到 4 个字符且连续出现两次即拒绝（如 abcdabcd）
MIN_REPEATED_CHUNK = 4


def _has_whitespace_or_control(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _has_sequential_run(value: str, run: int = MIN_SEQUENTIAL_RUN) -> bool:
    """是否存在长度为 run 的连续升序/降序字符。"""
    if run < 2 or len(value) < run:
        return False
    ascending = 1
    descending = 1
    for previous, current in zip(value, value[1:], strict=False):
        delta = ord(current) - ord(previous)
        ascending = ascending + 1 if delta == 1 else 1
        descending = descending + 1 if delta == -1 else 1
        if max(ascending, descending) >= run:
            return True
    return False


def _is_repetitive(value: str) -> bool:
    """整串是短片段重复，或任意位置出现 4+ 字符的相邻重复片段。"""
    length = len(value)
    for size in range(MIN_REPEATED_CHUNK, length // 2 + 1):
        if length % size == 0 and value == value[:size] * (length // size):
            return True
    for size in range(MIN_REPEATED_CHUNK, 9):
        for index in range(0, length - 2 * size + 1):
            if value[index : index + size] == value[index + size : index + 2 * size]:
                return True
    return False


def validate_secret(name: str, value: str) -> str:
    """强校验一条凭证；错误信息只包含变量名与规则，绝不回显凭证原文。"""
    if not value:
        raise ValueError(
            f"{name} 缺失：必须设置至少 {MIN_SECRET_LENGTH} 位的随机凭证"
        )
    if _has_whitespace_or_control(value):
        raise ValueError(f"{name} 不能包含空白、换行或控制字符")
    lowered = value.lower()
    if lowered in WEAK_SECRETS or lowered.startswith(WEAK_SECRET_PREFIXES):
        raise ValueError(
            f"{name} 使用了已废弃的弱默认值或可猜测前缀，必须更换为随机凭证"
        )
    if any(token in lowered for token in WEAK_SECRET_SUBSTRINGS):
        raise ValueError(f"{name} 包含常见弱口令片段，必须更换为随机凭证")
    if len(value) < MIN_SECRET_LENGTH:
        raise ValueError(f"{name} 强度不足：至少需要 {MIN_SECRET_LENGTH} 位随机凭证")
    if len(set(value)) < MIN_SECRET_UNIQUE_CHARS:
        raise ValueError(
            f"{name} 强度不足：至少需要 {MIN_SECRET_UNIQUE_CHARS} 种不同字符"
        )
    if lowered.isdigit():
        raise ValueError(f"{name} 强度不足：不能是纯数字")
    if _has_sequential_run(value):
        raise ValueError(f"{name} 包含连续字符序列，必须更换为随机凭证")
    if _is_repetitive(value):
        raise ValueError(f"{name} 是重复片段构造的弱值，必须更换为随机凭证")
    return value


def _require_non_empty(name: str, value: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{name} 不能为空")
    return value


def validate_oidc_url(
    name: str, value: str, *, require_https: bool, allow_query: bool = False
) -> str:
    """校验 OIDC Issuer / JWKS URL 是规范的绝对 URL。

    生产（docker）强制 HTTPS；local/test 允许显式使用 HTTP。拒绝用户信息、
    片段与（Issuer 的）查询串，避免歧义 URL 绕过同源判断。
    """
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ValueError(f"{name} 不是合法 URL") from exc
    schemes = {"https"} if require_https else {"https", "http"}
    if parts.scheme not in schemes:
        allowed = "HTTPS" if require_https else "HTTPS/HTTP"
        raise ValueError(f"{name} 必须使用 {allowed}")
    if not parts.netloc or not parts.hostname:
        raise ValueError(f"{name} 必须包含主机名")
    if parts.username or parts.password:
        raise ValueError(f"{name} 不能包含用户名或密码")
    if parts.fragment:
        raise ValueError(f"{name} 不能包含片段（#）")
    if parts.query and not allow_query:
        raise ValueError(f"{name} 不能包含查询串")
    return value


def validate_database_url_override(value: str) -> str:
    """校验兼容入口 DATABASE_URL：驱动、必要字段与密码强度。"""
    try:
        url = make_url(value)
    except ArgumentError as exc:
        raise ValueError("DATABASE_URL 格式无效；密码必须自行 percent-encode") from exc
    if url.drivername != "postgresql+asyncpg":
        raise ValueError("DATABASE_URL 必须使用 postgresql+asyncpg:// 驱动")
    if not url.username or not url.password:
        raise ValueError("DATABASE_URL 必须包含用户名与密码")
    if not url.host or not url.database:
        raise ValueError("DATABASE_URL 必须包含主机与数据库名")
    validate_secret("DATABASE_URL 中的密码", url.password)
    return value


def validate_redis_url_override(value: str) -> str:
    """校验兼容入口 REDIS_URL：协议、主机端口与密码强度。"""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError("REDIS_URL 格式无效；密码必须自行 percent-encode") from exc
    if parts.scheme not in {"redis", "rediss"}:
        raise ValueError("REDIS_URL 必须以 redis:// 或 rediss:// 开头")
    if not parts.hostname or not port:
        raise ValueError("REDIS_URL 必须包含主机与端口")
    validate_secret("REDIS_URL 中的密码", unquote(parts.password or ""))
    return value


def render_database_uri(database_url: str, *, drivername: str) -> str:
    """解析 SQLAlchemy URL 并按 libpq URI 规则重新 percent-encode。

    SQLAlchemy 自己的 `render_as_string` 把空格与 `+` 当作安全字符保留，
    libpq（psycopg）的 URI 解析会拒绝未编码的空格。这里统一解码后重新编码，
    使 psycopg DSN、显式 URL 覆盖与组件配置得到同一种规范形式。
    """
    url = make_url(database_url)
    userinfo = ""
    if url.username is not None:
        userinfo = quote(url.username, safe="")
        if url.password is not None:
            userinfo += ":" + quote(url.password, safe="")
        userinfo += "@"
    host = url.host or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{url.port}" if url.port is not None else ""
    database = quote(url.database or "", safe="")
    query = ""
    if url.query:
        pairs = [
            f"{quote(str(key), safe='')}={quote(str(item), safe='')}"
            for key, value in url.query.items()
            for item in (value if isinstance(value, (list, tuple)) else [value])
        ]
        query = "?" + "&".join(pairs)
    return f"{drivername}://{userinfo}{host}{port}/{database}{query}"


class AppEnv(StrEnum):
    LOCAL = "local"
    DOCKER = "docker"
    TEST = "test"


class AuthMode(StrEnum):
    """REST 认证模式：两种模式互斥，不允许自动降级或混用。"""

    OIDC_JWT = "oidc_jwt"
    DEV_HEADER = "dev_header"


# OIDC 允许的非对称签名算法（显式白名单，禁止 none / HS*）
ASYMMETRIC_ALGORITHMS: frozenset[str] = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
    }
)


class LLMMode(StrEnum):
    RULE = "rule"
    OPENAI = "openai"


class EmbeddingMode(StrEnum):
    HASH = "hash"
    OPENAI = "openai"


class TaskTrigger(StrEnum):
    """工作流触发方式：inline 走 FastAPI BackgroundTasks（测试/单机），celery 走 worker。"""

    INLINE = "inline"
    CELERY = "celery"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------ 应用 ------------------------------
    app_name: str = "OpsPilot"
    app_version: str = "0.1.0"
    app_env: AppEnv = AppEnv.LOCAL
    api_prefix: str = "/api/v1"
    debug: bool = False

    # ------------------------------ 日志 ------------------------------
    log_level: str = "INFO"
    log_json: bool = True

    # ------------------------------ PostgreSQL ------------------------------
    # 组件配置是主入口；原始密码只在建立连接时拼装
    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "opspilot"
    postgres_password: SecretStr = Field(default=SecretStr(""))
    postgres_db: str = "opspilot"
    # 兼容覆盖入口：显式 URL 优先于组件配置，密码必须自行 percent-encode
    database_url: SecretStr | None = None
    db_echo: bool = False
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_connect_timeout: float = Field(default=5.0, gt=0)

    # ------------------------------ Redis ------------------------------
    redis_host: str = "127.0.0.1"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_db: int = Field(default=0, ge=0, le=15)
    redis_username: str = ""
    redis_password: SecretStr = Field(default=SecretStr(""))
    # 兼容覆盖入口：显式 URL 优先于组件配置，密码必须自行 percent-encode
    redis_url: SecretStr | None = None
    redis_key_prefix: str = "opspilot"
    cache_ttl_seconds: int = Field(default=60, ge=0)

    # ------------------------------ 安全 ------------------------------
    # 无可用默认值：任何环境都必须显式配置强凭证
    admin_token: SecretStr = Field(default=SecretStr(""))
    # 模拟管理接口（seed/reset）：默认关闭，仅 local/test 可显式开启
    demo_admin_enabled: bool = False
    # 认证模式：必须显式设置，没有默认值；两种模式互斥、互不回退
    # - oidc_jwt：仅接受 OIDC JWT，完全忽略 X-User-Id
    # - dev_header：仅接受 X-User-Id，且只允许 local/test 环境显式启用
    auth_mode: AuthMode | None = None

    # ------------------------------ OIDC JWT 资源服务器 ------------------------------
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    # 强制非对称算法白名单（禁止 none / HS*）
    oidc_algorithms: str = "RS256,RS384,RS512,ES256,ES384,ES512,PS256,PS384,PS512"
    # JWKS 缓存 TTL、未知 kid 强制刷新的冷却时间、IdP 请求超时、时间偏移容忍
    oidc_jwks_ttl_seconds: int = Field(default=300, ge=1, le=86400)
    oidc_jwks_refresh_cooldown_seconds: int = Field(default=30, ge=0, le=3600)
    oidc_http_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    oidc_leeway_seconds: int = Field(default=30, ge=0, le=300)

    # ------------------------------ LLM ------------------------------
    llm_mode: LLMMode = LLMMode.RULE
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: SecretStr = Field(default=SecretStr(""))
    openai_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = Field(default=30.0, gt=0)

    # ------------------------------ Embedding ------------------------------
    embedding_mode: EmbeddingMode = EmbeddingMode.HASH
    embedding_model: str = "text-embedding-3-small"
    embedding_dim: int = Field(default=1024, ge=8, le=4096)

    # ------------------------------ Milvus ------------------------------
    # 注意：环境变量不能叫 MILVUS_URI，pymilvus 会自动读取该变量并在 import 期解析为 HTTP 地址，
    # 用本地文件路径会直接抛 ConnectionConfigException，因此这里用 VECTOR_DB_URI。
    vector_db_uri: str = "./data/milvus.db"
    vector_db_collection: str = "opspilot_knowledge"

    # ------------------------------ MCP ------------------------------
    mcp_server_url: str = "http://127.0.0.1:8001/mcp"
    # 服务身份：只证明调用方是 OpsPilot 主应用/Worker；无默认值
    mcp_service_token: SecretStr = Field(default=SecretStr(""))
    mcp_timeout_seconds: float = Field(default=10.0, gt=0)
    # 用户身份：主应用签发短时 HMAC 令牌，MCP Server 独立验签；无默认值
    mcp_user_token_secret: SecretStr = Field(default=SecretStr(""))
    mcp_user_token_ttl_seconds: int = Field(
        default=DEFAULT_TOKEN_TTL_SECONDS, ge=30, le=3600
    )

    # ------------------------------ Langfuse ------------------------------
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = Field(default=SecretStr(""))
    langfuse_host: str = "https://cloud.langfuse.com"

    # ------------------------------ 策略与审批 ------------------------------
    approval_ttl_hours: int = Field(default=24, ge=1, le=168)
    max_clarify_rounds: int = Field(default=2, ge=0, le=5)
    duplicate_window_hours: int = Field(default=24, ge=1)
    # 变更窗口按业务时区判定（部署规范"以平台服务器时间为准"）
    business_timezone: str = "Asia/Shanghai"
    # LangGraph 单次执行的节点跳转上限，防止条件边死循环
    agent_recursion_limit: int = Field(default=25, ge=5, le=100)

    # ------------------------------ 异步任务（阶段七） ------------------------------
    # inline：FastAPI BackgroundTasks（测试/单进程演示）；celery：投递到 worker
    task_trigger: TaskTrigger = TaskTrigger.INLINE
    celery_queue: str = "opspilot"
    # 审批超时扫描间隔（celery beat）
    approval_scan_seconds: int = Field(default=300, ge=30, le=3600)
    # 任务级分布式锁 / 幂等键 / 只读缓存
    task_lock_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    # 任务执行租约：租约到期后允许其他 Worker 接管；心跳按 TTL/3 续租
    task_lease_ttl_seconds: int = Field(default=60, ge=30, le=3600)
    idempotency_ttl_seconds: int = Field(default=86400, ge=60)
    member_cache_ttl_seconds: int = Field(default=30, ge=0)
    project_cache_ttl_seconds: int = Field(default=60, ge=0)

    @model_validator(mode="after")
    def _validate_credentials(self) -> Settings:
        """统一强校验五类凭证；docker 环境额外要求显式声明裸头身份开关。"""
        errors: list[str] = []

        for name, secret in (
            ("ADMIN_TOKEN", self.admin_token),
            ("MCP_SERVICE_TOKEN", self.mcp_service_token),
            ("MCP_USER_TOKEN_SECRET", self.mcp_user_token_secret),
        ):
            try:
                validate_secret(name, secret.get_secret_value())
            except ValueError as exc:
                errors.append(str(exc))

        database_override = self._database_url_override()
        if database_override:
            try:
                validate_database_url_override(database_override)
            except ValueError as exc:
                errors.append(str(exc))
        else:
            try:
                validate_secret(
                    "POSTGRES_PASSWORD", self.postgres_password.get_secret_value()
                )
            except ValueError as exc:
                errors.append(str(exc))
            for name, value in (
                ("POSTGRES_HOST", self.postgres_host),
                ("POSTGRES_USER", self.postgres_user),
                ("POSTGRES_DB", self.postgres_db),
            ):
                try:
                    _require_non_empty(name, value)
                except ValueError as exc:
                    errors.append(str(exc))

        redis_override = self._redis_url_override()
        if redis_override:
            try:
                validate_redis_url_override(redis_override)
            except ValueError as exc:
                errors.append(str(exc))
        else:
            try:
                validate_secret("REDIS_PASSWORD", self.redis_password.get_secret_value())
            except ValueError as exc:
                errors.append(str(exc))
            try:
                _require_non_empty("REDIS_HOST", self.redis_host)
            except ValueError as exc:
                errors.append(str(exc))

        if self.auth_mode is None:
            errors.append(
                "AUTH_MODE 必须显式设置（oidc_jwt 或 dev_header），禁止静默降级"
            )
        elif self.auth_mode is AuthMode.DEV_HEADER and self.app_env is AppEnv.DOCKER:
            errors.append(
                "docker 环境禁止 AUTH_MODE=dev_header；请使用 oidc_jwt 并配置 OIDC_*"
            )
        elif self.auth_mode is AuthMode.OIDC_JWT:
            for name, value in (
                ("OIDC_ISSUER", self.oidc_issuer),
                ("OIDC_AUDIENCE", self.oidc_audience),
                ("OIDC_JWKS_URL", self.oidc_jwks_url),
            ):
                try:
                    _require_non_empty(name, value)
                except ValueError as exc:
                    errors.append(str(exc))
            # docker/生产强制 HTTPS；local/test 可显式使用 HTTP
            require_https = self.app_env is AppEnv.DOCKER
            if self.oidc_issuer:
                try:
                    validate_oidc_url(
                        "OIDC_ISSUER", self.oidc_issuer, require_https=require_https
                    )
                except ValueError as exc:
                    errors.append(str(exc))
            if self.oidc_jwks_url:
                try:
                    validate_oidc_url(
                        "OIDC_JWKS_URL",
                        self.oidc_jwks_url,
                        require_https=require_https,
                        allow_query=True,
                    )
                except ValueError as exc:
                    errors.append(str(exc))
            algorithms = self.oidc_algorithm_list
            invalid = [alg for alg in algorithms if alg not in ASYMMETRIC_ALGORITHMS]
            if not algorithms:
                errors.append("OIDC_ALGORITHMS 不能为空，必须声明非对称算法白名单")
            elif invalid:
                errors.append(
                    "OIDC_ALGORITHMS 只允许非对称算法：" + ", ".join(sorted(invalid))
                )

        if self.demo_admin_enabled and self.app_env is AppEnv.DOCKER:
            errors.append(
                "docker 环境禁止 DEMO_ADMIN_ENABLED=true；模拟管理接口仅限 local/test"
            )

        if errors:
            raise ValueError("凭证/配置校验失败：" + "；".join(errors))
        return self

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in allowed:
            raise ValueError(f"LOG_LEVEL 必须是 {sorted(allowed)} 之一")
        return level

    @field_validator("api_prefix")
    @classmethod
    def _normalize_api_prefix(cls, value: str) -> str:
        prefix = "/" + value.strip().strip("/")
        return prefix

    def _database_url_override(self) -> str:
        if self.database_url is None:
            return ""
        value = self.database_url.get_secret_value()
        return value if value.strip() else ""

    def _redis_url_override(self) -> str:
        if self.redis_url is None:
            return ""
        value = self.redis_url.get_secret_value()
        return value if value.strip() else ""

    @property
    def sqlalchemy_database_url(self) -> str:
        """实际连接 URL：显式 URL 优先，否则用组件与原始密码拼装（自动 percent-encode）。"""
        override = self._database_url_override()
        if override:
            return override
        return SQLAlchemyURL.create(
            drivername="postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)

    @property
    def redis_connection_url(self) -> str:
        """实际连接 URL：显式 URL 优先，否则用组件与原始密码拼装（自动 percent-encode）。"""
        override = self._redis_url_override()
        if override:
            return override
        password = quote(self.redis_password.get_secret_value(), safe="")
        username = quote(self.redis_username, safe="") if self.redis_username else ""
        userinfo = f"{username}:{password}@" if username else f":{password}@"
        return f"redis://{userinfo}{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def psycopg_database_url(self) -> str:
        """LangGraph checkpointer 用的 psycopg DSN；组件方式同样按 URI 规则 percent-encode。"""
        return render_database_uri(self.sqlalchemy_database_url, drivername="postgresql")

    @property
    def oidc_algorithm_list(self) -> list[str]:
        """解析后的算法白名单（去重、去空白、保持声明顺序）。"""
        seen: dict[str, None] = {}
        for item in self.oidc_algorithms.split(","):
            value = item.strip().upper()
            if value:
                seen.setdefault(value, None)
        return list(seen)

    @property
    def uses_oidc(self) -> bool:
        return self.auth_mode is AuthMode.OIDC_JWT

    @property
    def langfuse_enabled(self) -> bool:
        """三个关键配置齐全才启用 Trace，缺省时降级为 Noop。"""
        return bool(
            self.langfuse_public_key and self.langfuse_secret_key.get_secret_value()
        )

    @property
    def is_test(self) -> bool:
        return self.app_env is AppEnv.TEST


@lru_cache
def get_settings() -> Settings:
    """读取并缓存配置。缺失必填项时给出可定位的报错。"""
    try:
        return Settings()
    except ValidationError as exc:
        missing = sorted(
            str(err["loc"][0]).upper() for err in exc.errors() if err["type"] == "missing"
        )
        if missing:
            hint = f"缺少必填环境变量：{', '.join(missing)}"
        else:
            details = "; ".join(
                f"{err['loc'][0] if err['loc'] else 'config'}: {err['msg']}"
                for err in exc.errors()
            )
            hint = f"配置校验失败：{details}"
        raise RuntimeError(f"{hint}。请参考 .env.example 创建 .env 文件") from exc
