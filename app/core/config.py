"""统一配置中心。

所有配置项来自环境变量（本地可放在 .env）。必填项缺失时 `get_settings()`
会抛错并指明变量名，服务直接启动失败，避免带着错误配置跑起来。
"""

from __future__ import annotations

import logging
from enum import StrEnum
from functools import lru_cache

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.mcp.auth import DEFAULT_TOKEN_TTL_SECONDS, DEV_USER_TOKEN_SECRET

logger = logging.getLogger(__name__)


class AppEnv(StrEnum):
    LOCAL = "local"
    DOCKER = "docker"
    TEST = "test"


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
    database_url: str
    db_echo: bool = False
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_connect_timeout: float = Field(default=5.0, gt=0)

    # ------------------------------ Redis ------------------------------
    redis_url: str
    redis_key_prefix: str = "opspilot"
    cache_ttl_seconds: int = Field(default=60, ge=0)

    # ------------------------------ 安全 ------------------------------
    # 无可用默认值：本地/容器必须显式配置；测试环境由下方校验器注入固定值
    admin_token: str = ""
    # 是否接受可信请求头 X-User-Id（开发态简化方案）；docker 环境必须显式声明
    allow_header_auth: bool = True

    # ------------------------------ LLM ------------------------------
    llm_mode: LLMMode = LLMMode.RULE
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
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
    # 服务身份：只证明调用方是 OpsPilot 主应用/Worker
    mcp_service_token: str = "dev-mcp-token"
    mcp_timeout_seconds: float = Field(default=10.0, gt=0)
    # 用户身份：主应用签发短时 HMAC 令牌，MCP Server 独立验签
    mcp_user_token_secret: str = DEV_USER_TOKEN_SECRET
    mcp_user_token_ttl_seconds: int = Field(
        default=DEFAULT_TOKEN_TTL_SECONDS, ge=30, le=3600
    )

    # ------------------------------ Langfuse ------------------------------
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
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
    idempotency_ttl_seconds: int = Field(default=86400, ge=60)
    member_cache_ttl_seconds: int = Field(default=30, ge=0)
    project_cache_ttl_seconds: int = Field(default=60, ge=0)

    @model_validator(mode="after")
    def _harden_security(self) -> Settings:
        """测试环境注入固定令牌；docker 环境禁止隐式启用默认令牌与裸头身份。"""
        if self.app_env is AppEnv.TEST and not self.admin_token:
            # 仅测试环境提供确定性令牌，避免每个用例重复传参
            self.admin_token = "dev-admin-token"
        if self.app_env is not AppEnv.DOCKER:
            return self
        if not self.admin_token or self.admin_token == "dev-admin-token":
            raise ValueError("docker 环境必须显式设置非默认的 ADMIN_TOKEN")
        if (
            not self.mcp_user_token_secret
            or self.mcp_user_token_secret == DEV_USER_TOKEN_SECRET
        ):
            raise ValueError(
                "docker 环境必须显式设置非默认的 MCP_USER_TOKEN_SECRET"
            )
        if "allow_header_auth" not in self.model_fields_set:
            raise ValueError(
                "docker 环境必须显式声明 ALLOW_HEADER_AUTH=true/false，禁止依赖默认值"
            )
        if self.allow_header_auth:
            # 演示用途必须显式开启；生产部署应关闭并接入真实鉴权
            logger.warning(
                "security.header_auth_enabled",
                extra={"event": "security", "app_env": self.app_env.value},
            )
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

    @field_validator("database_url")
    @classmethod
    def _require_asyncpg_driver(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL 必须使用 postgresql+asyncpg:// 驱动")
        return value

    @field_validator("redis_url")
    @classmethod
    def _require_redis_scheme(cls, value: str) -> str:
        if not value.startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL 必须以 redis:// 或 rediss:// 开头")
        return value

    @property
    def langfuse_enabled(self) -> bool:
        """三个关键配置齐全才启用 Trace，缺省时降级为 Noop。"""
        return bool(self.langfuse_public_key and self.langfuse_secret_key)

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
