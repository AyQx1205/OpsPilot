from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Iterator
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy.engine import make_url

from app.core.config import AppEnv, AuthMode, Settings
from app.db.models.enums import (
    ApprovalStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.workflow import Approval, OpRequest, Task
from app.main import create_app
from app.mcp.auth import mint_user_token
from app.mcp.client.manager import MCPError
from app.mcp.server.app import mcp

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"

# milvus-lite 在进程退出时会向已关闭的日志流写日志，屏蔽其回溯噪音
logging.raiseExceptions = False

# 测试专用的强凭证（与生产默认无关）：五类凭证在测试环境同样强校验，
# 不再有 "dev-admin-token" / "dev-mcp-*" 之类自动注入的弱令牌。
# 取值满足强校验基线：≥32 位、≥8 种不同字符、无空白/控制字符、无弱口令片段。
TEST_POSTGRES_PASSWORD = os.getenv("TEST_POSTGRES_PASSWORD", "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya")
TEST_REDIS_PASSWORD = os.getenv("TEST_REDIS_PASSWORD", "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya")
TEST_ADMIN_TOKEN = os.getenv("TEST_ADMIN_TOKEN", "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy")
TEST_MCP_SERVICE_TOKEN = "Xr4Km8Qp2Zv7Nc3Wb9Lt5Hs1Jd6Gf0Ya"
TEST_MCP_USER_TOKEN_SECRET = "Wm6Qz2Vr9Kp4Xc8Nb3Lt7Hs1Jd5Gf0Ya"
ADMIN_TOKEN = TEST_ADMIN_TOKEN

BASE_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://opspilot:"
    f"{quote(TEST_POSTGRES_PASSWORD, safe='')}@127.0.0.1:15432/opspilot",
)
TEST_REDIS_URL = os.getenv(
    "TEST_REDIS_URL",
    f"redis://:{quote(TEST_REDIS_PASSWORD, safe='')}@127.0.0.1:16379/0",
)

# 代码内部仍有少量 get_settings() 调用（例如 MCP 工具验签）；让测试进程的环境变量
# 覆盖工作区 .env 中的旧配置，保证这些调用也拿到强凭证并指向测试服务。
os.environ.update(
    {
        "AUTH_MODE": AuthMode.DEV_HEADER.value,
        "ADMIN_TOKEN": TEST_ADMIN_TOKEN,
        "MCP_SERVICE_TOKEN": TEST_MCP_SERVICE_TOKEN,
        "MCP_USER_TOKEN_SECRET": TEST_MCP_USER_TOKEN_SECRET,
        "POSTGRES_PASSWORD": TEST_POSTGRES_PASSWORD,
        "REDIS_PASSWORD": TEST_REDIS_PASSWORD,
        "DATABASE_URL": BASE_DATABASE_URL,
        "REDIS_URL": TEST_REDIS_URL,
    }
)

ALL_TABLES = (
    "audit_logs",
    "executions",
    "approvals",
    "op_requests",
    "task_events",
    "tasks",
    "permissions",
    "deployments",
    "resource_quotas",
    "resources",
    "project_members",
    "projects",
    "users",
)


def _split_url(url: str) -> tuple[str, str]:
    prefix, name = url.rsplit("/", 1)
    return prefix, name


def _asyncpg_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def _create_database_if_missing(admin_dsn: str, db_name: str) -> None:
    conn = await asyncpg.connect(admin_dsn)
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db_name)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


async def _truncate_all(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f"TRUNCATE TABLE {', '.join(ALL_TABLES)} RESTART IDENTITY CASCADE")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def database_url() -> str:
    """集成测试专用库：自动创建 + 执行 Alembic 迁移，不污染开发库。"""
    prefix, name = _split_url(BASE_DATABASE_URL)
    test_name = name if name.endswith("_test") else f"{name}_test"
    url = f"{prefix}/{test_name}"
    admin_dsn = _asyncpg_dsn(f"{prefix}/postgres")
    asyncio.run(_create_database_if_missing(admin_dsn, test_name))

    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["sqlalchemy_url"] = url
    command.upgrade(config, "head")
    return url


@pytest.fixture
def settings(database_url: str) -> Settings:
    """构造测试配置：不读 .env，显式提供组件配置与强凭证（与测试服务一致）。"""
    parsed = make_url(database_url)
    redis_parts = urlsplit(TEST_REDIS_URL)
    redis_db = int((redis_parts.path or "/0").strip("/") or "0")
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        auth_mode=AuthMode.DEV_HEADER,
        # 测试环境显式开启模拟管理接口；默认关闭由单元测试与路由测试覆盖
        demo_admin_enabled=True,
        admin_token=TEST_ADMIN_TOKEN,
        mcp_service_token=TEST_MCP_SERVICE_TOKEN,
        mcp_user_token_secret=TEST_MCP_USER_TOKEN_SECRET,
        postgres_host=parsed.host or "127.0.0.1",
        postgres_port=parsed.port or 5432,
        postgres_user=parsed.username or "opspilot",
        postgres_password=parsed.password or "",
        postgres_db=parsed.database or "opspilot",
        redis_host=redis_parts.hostname or "127.0.0.1",
        redis_port=redis_parts.port or 6379,
        redis_db=redis_db,
        redis_username=redis_parts.username or "",
        redis_password=unquote(redis_parts.password or ""),
        # 显式传入空覆盖入口，避免进程环境里的 DATABASE_URL / REDIS_URL 抢占组件配置
        database_url="",
        redis_url="",
        redis_key_prefix="opspilot-test",
        db_pool_size=2,
        db_max_overflow=0,
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """with 语句会执行 lifespan；依赖不可用时服务仍可启动，探针如实上报。"""
    with TestClient(app) as test_client:
        yield test_client


TEST_REDIS_KEY_PREFIX = "opspilot-test"


def _truncate_redis() -> None:
    """清理测试专用前缀的 Redis 键，避免与本地开发数据互相污染。"""
    import redis as redis_sync

    client = redis_sync.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        keys = list(client.scan_iter(match=f"{TEST_REDIS_KEY_PREFIX}:*"))
        if keys:
            client.delete(*keys)
    finally:
        client.close()


@pytest.fixture
def clean_db(database_url: str) -> None:
    """清空集成测试库中的全部数据，保证用例之间互不影响。"""
    asyncio.run(_truncate_all(_asyncpg_dsn(database_url)))
    _truncate_redis()


@pytest.fixture
def db_dsn(database_url: str) -> str:
    """原生 asyncpg DSN，供需要直连数据库的用例使用。"""
    return _asyncpg_dsn(database_url)


@pytest.fixture
def seeded_client(clean_db: None, client: TestClient) -> TestClient:
    """已灌入种子数据的客户端。"""
    response = client.post("/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert response.status_code == 200, response.text
    return client


class McpCaller:
    """内存 MCP 客户端：解开信封返回 data，业务失败抛 MCPError（与真实客户端一致）。

    注意：anyio 的 cancel scope 要求会话与测试用例在同一个任务里开闭，
    因此必须在用例内部 `async with McpCaller()`，不能做成 fixture 持有的长生命周期对象。
    """

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> McpCaller:
        self._stack = AsyncExitStack()
        self._session = await self._stack.enter_async_context(
            create_connected_server_and_client_session(mcp)
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._stack is not None
        await self._stack.aclose()

    async def close(self) -> None:
        """与真实客户端接口对齐（会话由 __aexit__ 关闭）。"""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        actor = arguments.get("actor")
        if isinstance(actor, int) and "actor_token" not in arguments:
            arguments = {
                **arguments,
                "actor_token": mint_user_token(
                    actor, tool=name, secret=TEST_MCP_USER_TOKEN_SECRET
                ),
            }
        assert self._session is not None
        payload = (await self._session.call_tool(name, arguments)).structuredContent
        assert isinstance(payload, dict), f"{name} 返回结构异常"
        if not payload.get("ok"):
            error = payload.get("error") or {}
            raise MCPError(
                str(error.get("message") or "工具调用失败"),
                code=str(error.get("code") or "MCP_ERROR"),
                details=error.get("details") or {},
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        return await self.call_tool(name, arguments)


@pytest.fixture
def mcp_caller() -> type[McpCaller]:
    """返回 McpCaller 类，由用例自己 async with 打开会话。"""
    return McpCaller


@pytest.fixture
def approved_request_factory() -> Any:
    """创建一张"已审批"的申请单（含任务与审批记录），供 MCP 写工具安全测试使用。"""

    async def create(
        database: Any,
        *,
        actor_id: int,
        project_id: int,
        request_type: str,
        payload: dict[str, Any],
        request_status: str = "approved",
        approval_status: str = "approved",
        task_user_id: int | None = None,
        task_project_id: int | None = None,
        risk_level: int = 2,
    ) -> int:
        task_id = uuid.uuid4()
        now = datetime.now(UTC)
        async with database.session() as session:
            session.add(
                Task(
                    id=task_id,
                    user_id=task_user_id if task_user_id is not None else actor_id,
                    project_id=(
                        task_project_id if task_project_id is not None else project_id
                    ),
                    input_text="MCP 安全边界测试任务",
                    status=TaskStatus.WAITING_APPROVAL,
                )
            )
            await session.flush()
            request = OpRequest(
                request_no=f"REQ-SEC-{uuid.uuid4().hex[:10]}",
                task_id=task_id,
                type=RequestType(request_type),
                project_id=project_id,
                applicant_id=actor_id,
                payload=payload,
                payload_hash=uuid.uuid4().hex,
                status=RequestStatus(request_status),
                risk_level=risk_level,
                approval_required=True,
                policy_report={"source": "test"},
            )
            session.add(request)
            await session.flush()
            session.add(
                Approval(
                    request_id=request.id,
                    task_id=task_id,
                    status=ApprovalStatus(approval_status),
                    required_role=UserRole.MAINTAINER,
                    expires_at=now + timedelta(hours=24),
                    decided_at=None if approval_status == "pending" else now,
                )
            )
            await session.flush()
            return int(request.id)

    return create
