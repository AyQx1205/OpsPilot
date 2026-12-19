# OpsPilot

[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-0.6%2B-1c3d5a.svg)](https://langchain-ai.github.io/langgraph/)
[![MCP](https://img.shields.io/badge/MCP-streamable--http-6b4fbb.svg)](https://modelcontextprotocol.io/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

基于 **LangGraph + MCP** 的智能 DevOps 运维 Agent 平台。工程师用自然语言提出运维需求，系统完成意图理解、参数补全、规范检索、工具取证、确定性策略校验、人工审批与操作执行，并把全过程写入审计与 Trace。

> **项目状态**：`v0.1.0`，功能完整演示版。对接的是自建模拟资源 / 权限 / 部署系统，**不连接真实云厂商或生产环境**。开发进度与阶段验收记录见 [PLAN.md](PLAN.md)，开发总纲见 [MAIN.md](MAIN.md)。

---

## 目录

- [1. 项目简介](#1-项目简介)
- [2. 核心特性](#2-核心特性)
- [3. 系统架构](#3-系统架构)
- [4. 技术栈](#4-技术栈)
- [5. 目录结构](#5-目录结构)
- [6. 快速开始](#6-快速开始)
- [7. 配置说明](#7-配置说明)
- [8. 使用示例](#8-使用示例)
- [9. API 参考](#9-api-参考)
- [10. MCP 工具服务](#10-mcp-工具服务)
- [11. 知识库与混合检索](#11-知识库与混合检索)
- [12. 异步执行、缓存与可观测性](#12-异步执行缓存与可观测性)
- [13. 数据库与迁移](#13-数据库与迁移)
- [14. 测试与质量](#14-测试与质量)
- [15. Docker Compose 部署](#15-docker-compose-部署)
- [16. 评测](#16-评测)
- [17. 安全说明](#17-安全说明)
- [18. 已知限制](#18-已知限制)
- [19. 故障排查](#19-故障排查)
- [20. 参与贡献](#20-参与贡献)
- [21. 许可证](#21-许可证)

---

## 1. 项目简介

OpsPilot 面向企业研发运维场景，支持三类可演示的业务：

| 业务 | 示例需求 | 典型风险 |
|---|---|---|
| 测试环境资源申请 | “帮我给项目 A 申请一台 2 核 4G 的测试服务器” | 配额超限、跨项目占用 |
| 项目权限申请 | “给 erin 开通项目 B 的部署权限，只到月底” | 越级授权、重复授权 |
| 部署变更申请 | “把项目 B 的 order-service 部署到 staging，版本 v1.4.2” | 版本不可用、变更窗口、prod 缺回滚版本 |

设计遵循五条原则：

1. **确定性优先**：所有高风险判定由纯 Python 策略引擎完成，LLM 只负责理解与抽取，**不得绕过策略**。
2. **人在环路**：高风险操作必须经人工审批，未经审批不得执行；恢复工作流不会重复执行已完成的副作用。
3. **幂等与可重试**：写工具强制幂等键，任务执行有台账，重复投递与恢复重试不会产生双份副作用。
4. **可审计**：业务记录、审批、执行台账、审计日志与任务事件形成可追溯链路。
5. **失败关闭（fail-closed）**：证据缺失、策略异常、依赖不可用时默认拒绝，而不是放行。

## 2. 核心特性

| 能力 | 实现要点 | 代码位置 |
|---|---|---|
| 需求理解与参数补全 | 规则 / OpenAI 兼容两种 LLM 实现，结构化输出，最多 `MAX_CLARIFY_ROUNDS` 轮追问 | `app/agent/llm/`、`app/agent/nodes/understanding.py` |
| 工作流编排 | LangGraph `StateGraph` + 条件边 + Postgres Checkpointer + interrupt/resume | `app/agent/graph.py`、`app/agent/runner.py` |
| 知识检索 | BM25（jieba 分词）+ Milvus 向量 + RRF 融合 + 规则加权 | `app/rag/` |
| 工具取证与执行 | 独立 MCP Server，10 个工具，双层身份校验 | `app/mcp/` |
| 确定性策略引擎 | zone/env、项目归属、配额、权限、部署可行性、变更窗口与重复申请七条规则 | `app/services/policy_engine.py` |
| 审批与幂等 | 审批 CAS、执行台账、PostgreSQL advisory lock + lease fencing、提交幂等键 | `app/services/workflow_service.py`、`app/services/lease_service.py` |
| 异步与缓存 | Celery worker/beat，Redis 幂等快路径、只读缓存与 broker/backend | `app/worker/`、`app/services/` |
| 观测 | Langfuse Trace（无 key 自动降级为 Noop） | `app/observability/tracing.py` |

## 3. 系统架构

```mermaid
flowchart LR
    U[工程师] -->|自然语言| API[FastAPI API]
    API -->|提交任务| Q[[Celery / BackgroundTasks]]
    Q --> G[LangGraph 工作流]
    G --> L[LLM 理解与抽取]
    G --> R[BM25 + Milvus 检索]
    G --> P[确定性策略引擎]
    G -->|中断等待| A[人工审批]
    A -->|恢复| G
    G -->|工具调用| M[MCP Server]
    M --> DB[(PostgreSQL)]
    M --> S[模拟资源/权限/部署]
    API --> DB
    API --> RD[(Redis)]
    Q --> RD
    G -.Trace.-> LF[Langfuse]
```

**组件职责**

| 组件 | 职责 |
|---|---|
| API 服务 | 任务提交 / 状态查询 / 审批 / 申请与执行记录查询；探针与元信息 |
| Agent Runtime | 意图识别、参数补全、知识检索、工具取证、策略校验、执行与回读 |
| MCP Server | 独立进程暴露 10 个工具，负责参数校验、身份与项目校验、幂等、审计 |
| 策略引擎 | 纯函数规则集，输出 `allow` / `need_approval` / `deny`、风险等级与引用条款 |
| 模拟业务系统 | 资源池、配额、项目成员、权限、部署版本，全部为本地造数 |

更完整的选型与工作流说明见 [docs/architecture.md](docs/architecture.md) 与 [docs/workflow.md](docs/workflow.md)；工作流图见 [docs/graph.png](docs/graph.png)。

## 4. 技术栈

| 层次 | 技术 | 用途 |
|---|---|---|
| 运行时 | Python 3.12+、asyncio | 服务与工作流运行时 |
| Web | FastAPI、Pydantic v2、Uvicorn | HTTP 接口、参数校验、应用工厂模式 |
| 编排 | LangChain、LangGraph | 模型接入、结构化输出、状态机、中断恢复 |
| 工具协议 | MCP（FastMCP，streamable-http） | 工具服务端与客户端会话 |
| 数据 | PostgreSQL 16、SQLAlchemy 2.0 async、asyncpg、Alembic | 业务数据、审计、迁移 |
| 缓存与任务 | Redis 7、Celery 5 | 提交幂等快路径、只读缓存、broker/backend、异步执行与定时扫描 |
| 检索 | BM25（rank-bm25 + jieba）、Milvus（Lite / standalone） | 关键词与向量混合检索 |
| 观测 | Langfuse | LLM / Agent Trace（可选） |
| 工具链 | pytest、pytest-asyncio、pytest-cov、ruff、mypy | 测试与静态检查 |
| 部署 | Docker、Docker Compose | 一键启动完整栈 |

## 5. 目录结构

```text
OpsPilot/
├── app/
│   ├── api/               # FastAPI 依赖、路由汇总、v1 业务路由
│   ├── agent/             # LLM 适配、提示词、节点、状态机、执行入口
│   ├── core/              # 配置、日志、异常、身份、Redis、时钟、ID、平台兼容
│   ├── db/                # 连接层、ORM 模型、仓储、LangGraph Checkpointer
│   ├── mcp/               # 工具契约、MCP Server（guard/tools）、MCP Client
│   ├── observability/     # Langfuse 接入与降级
│   ├── rag/               # 文档加载、切分、BM25、Milvus、混合检索
│   ├── schemas/           # API DTO 与三类申请 payload 契约
│   ├── services/          # 策略引擎、工作流、任务、缓存/锁/幂等、种子数据
│   ├── worker/            # Celery 应用与任务
│   └── main.py            # 应用工厂入口
├── knowledge/             # 四类运维规范（resource / permission / deploy / security）
├── evals/                 # 端到端评测场景与检索评测集、指标报告
├── scripts/               # 种子、ingest、评测、图导出、审批超时、演示脚本
├── tests/                 # unit（纯函数/路由）与 integration（依赖 PG/Redis/Milvus）
├── migrations/            # Alembic 迁移
├── docker/                # Dockerfile
├── docs/                  # 架构、数据库、工作流、MCP、安全边界、技术讲解
├── docker-compose.yml
├── docker-compose.dev.yml # 本地开发 overlay（端口只绑定 127.0.0.1）
├── pyproject.toml
└── .env.example
```

## 6. 快速开始

### 6.1 前置要求

- Python **3.12+**（本地验证环境为 3.13.7；Docker 镜像固定 `python:3.12-slim`）
- Docker 24+ 与 Docker Compose v2
- Windows / Linux / macOS。Windows 下 Celery worker 必须使用 `--pool=solo`

### 6.2 创建环境并安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

> POSIX 环境把 `.\.venv\Scripts\python.exe` 换成 `.venv/bin/python` 即可，下文同理。

### 6.3 生成配置文件

使用脚本生成带随机强凭证的 `.env`（拒绝覆盖已有文件，且不回显密钥）：

```powershell
# Windows
.\.venv\Scripts\python.exe scripts\generate_env.py

# Linux / macOS
.venv/bin/python scripts/generate_env.py
```

也可以把生成结果写到新路径（目标已存在时仍会拒绝覆盖）：

```powershell
.\.venv\Scripts\python.exe scripts\generate_env.py --output .env.local
```

生成器输出 43 字符的 URL-safe 随机 token，满足“至少 32 位、至少 8 种不同字符”的基线，可直接通过启动校验。`.env.example` 不包含任何可直接使用的密钥；五类凭证（`ADMIN_TOKEN`、`MCP_SERVICE_TOKEN`、`MCP_USER_TOKEN_SECRET`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD`）缺失、过短、字符分布过低或沿用历史弱默认值都会让服务启动失败，见 [7.9 环境差异与强制校验](#79-环境差异与强制校验)。

> 单进程演示建议在 `.env` 中设置 `TASK_TRIGGER=inline`。`.env.example` 默认是 `celery`，此时必须同时启动 worker/beat，否则提交任务会返回 `503 BROKER_UNAVAILABLE`。

### 6.4 启动基础设施

```powershell
# 本地开发必须叠加 dev overlay：只有它会把端口发布到 127.0.0.1
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis
```

dev overlay 的宿主端口为 `15432`（PostgreSQL）与 `16379`（Redis），只绑定 `127.0.0.1`，避免与本机已安装的 5432/6379 冲突。它同时把应用服务切到 `APP_ENV=local` + `AUTH_MODE=dev_header`（开发态 `X-User-Id` 身份），不需要 OIDC 参数。默认的 `docker compose up`（不带 dev overlay）不发布任何宿主机端口，且保持 `APP_ENV=docker` + `AUTH_MODE=oidc_jwt` 的生产限制，只适合容器内网访问或生产部署。

### 6.5 初始化数据库与演示数据

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts\seed_demo.py
```

种子数据是确定性的、可重复执行的幂等 Upsert。`scripts\seed_demo.py` 与 `POST /api/v1/admin/seed` 共用同一套逻辑。后者仅在 `DEMO_ADMIN_ENABLED=true`（local/test）时注册；docker/正式部署不暴露该接口。`reset` 只清流程数据，历史审计保留。

### 6.6 构建知识库索引

```powershell
.\.venv\Scripts\python.exe scripts\ingest_kb.py
```

索引落在 `data/bm25_index.json` 与 `data/milvus.db`（Milvus Lite 单文件）。

### 6.7 启动服务

MCP 工具服务（独立进程，默认 `127.0.0.1:8001`）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.mcp.server.app:create_http_app --factory --reload --port 8001
```

主应用（应用工厂模式，必须带 `--factory`，默认 `127.0.0.1:8000`）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --reload
```

需要 Celery 时（`TASK_TRIGGER=celery`）：

```powershell
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app worker --pool=solo --loglevel=info
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app beat --loglevel=info
```

### 6.8 验证

```powershell
curl.exe http://127.0.0.1:8000/healthz
curl.exe http://127.0.0.1:8000/readyz
curl.exe -H "X-User-Id: 1" http://127.0.0.1:8000/api/v1/projects
```

交互式接口文档：<http://127.0.0.1:8000/docs>

## 7. 配置说明

配置由 `pydantic-settings` 统一管理，优先级：**进程环境变量 > `.env` 文件 > 代码默认值**。必填项缺失或取值非法时，服务在启动阶段直接失败并指出变量名（见 `app/core/config.py`）。

### 7.1 应用与日志

| 变量 | 默认值 | 说明 |
|---|---|---|
| `APP_NAME` | `OpsPilot` | 服务名 |
| `APP_VERSION` | `0.1.0` | 版本号，写入 `/api/v1/meta` |
| `APP_ENV` | `local` | `local` / `docker` / `test`，影响安全校验与默认行为 |
| `API_PREFIX` | `/api/v1` | 业务接口统一前缀 |
| `DEBUG` | `false` | 仅记录告警；应用强制 `debug=False`，避免调试页绕过统一异常信封 |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| `LOG_JSON` | `true` | `true` 输出单行 JSON，`false` 输出可读文本 |

### 7.2 数据库与缓存

| 变量 | 默认值 | 说明 |
|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` | `127.0.0.1` / `5432` | PostgreSQL 地址（组件配置主入口） |
| `POSTGRES_USER` / `POSTGRES_DB` | `opspilot` / `opspilot` | 数据库用户与库名 |
| `POSTGRES_PASSWORD` | **必填（强）** | 原始密码；应用用 SQLAlchemy URL 自动 percent-encode，可含 `@ : / ? # % +` 等特殊字符 |
| `DATABASE_URL` | 空 | 仅作兼容覆盖入口；显式给出时优先于组件配置，**直接 URL 必须自行 percent-encode 密码**，密码同样通过强校验 |
| `DB_ECHO` | `false` | 输出 SQL |
| `DB_POOL_SIZE` | `5` | 连接池大小（1–50） |
| `DB_MAX_OVERFLOW` | `5` | 池溢出上限（0–50） |
| `DB_CONNECT_TIMEOUT` | `5` | 连接超时（秒） |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` | `127.0.0.1` / `6379` / `0` | Redis 组件配置 |
| `REDIS_USERNAME` | 空 | 可选 ACL 用户名；使用默认用户时留空 |
| `REDIS_PASSWORD` | **必填（强）** | 原始密码；应用自动 percent-encode。只读缓存、提交幂等快路径与 Celery broker/backend 共用同一个密码 |
| `REDIS_URL` | 空 | 仅作兼容覆盖入口；同样是“显式优先 + 必须自行编码 + 强校验” |
| `REDIS_KEY_PREFIX` | `opspilot` | 键前缀，避免与其他项目共用实例时冲突 |
| `CACHE_TTL_SECONDS` | `60` | 只读缓存 TTL；`0` 表示停用缓存（不写永久键） |

### 7.3 安全

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ADMIN_TOKEN` | 空 | 管理接口令牌（请求头 `X-Admin-Token`）。必须为至少 32 位、8 种以上不同字符的随机强凭证，缺失或弱值启动失败 |
| `DEMO_ADMIN_ENABLED` | `false` | 模拟管理接口（`/admin/seed`、`/admin/reset`）开关。仅 `APP_ENV=local/test` 可开启；docker 开启会启动失败。默认关闭时不注册路由（404 且不出现在 OpenAPI） |
| `AUTH_MODE` | **必填** | `oidc_jwt` 或 `dev_header`，没有默认值，两种模式互斥且不会自动降级 |

### 7.4 认证模式与 OIDC

**`AUTH_MODE` 是 REST 认证的唯一开关：**

| 模式 | 行为 | 允许环境 |
|---|---|---|
| `oidc_jwt` | 只接受 `Authorization: Bearer <JWT>`；**完全忽略 `X-User-Id`**；JWT `sub` 通过 `users.external_subject` 映射本地活跃用户 | 所有环境（生产/CI 唯一选择） |
| `dev_header` | 只接受 `X-User-Id`；不解析 `Authorization` | 仅 `APP_ENV=local/test`；docker 环境启动失败 |

管理员 `X-Admin-Token` 与上述模式无关：JWT claims、项目 owner、普通用户身份都不能访问 `/api/v1/admin/*`。
模拟管理接口还要求 `DEMO_ADMIN_ENABLED=true` 且 `APP_ENV=local/test`；默认关闭时路由根本不存在（404），而不是“存在但 403”。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OIDC_ISSUER` | 空 | `AUTH_MODE=oidc_jwt` 时必填，精确匹配 token 的 `iss` |
| `OIDC_AUDIENCE` | 空 | 必填，token `aud` 必须包含该值 |
| `OIDC_JWKS_URL` | 空 | 必填，必须是 http(s)；**只信任该地址**，token 中的 `jku`/`x5u` 一律忽略 |
| `OIDC_ALGORITHMS` | `RS256,...PS512` | 非对称算法白名单；`none` 与 `HS*` 会被配置校验拒绝 |
| `OIDC_JWKS_TTL_SECONDS` | `300` | JWKS 缓存 TTL，过期后自动刷新（支持 key rotation） |
| `OIDC_JWKS_REFRESH_COOLDOWN_SECONDS` | `30` | 未知 `kid` 强制刷新的冷却时间，防止被未知 kid 打爆 IdP |
| `OIDC_HTTP_TIMEOUT_SECONDS` | `5` | 拉取 JWKS 的超时 |
| `OIDC_LEEWAY_SECONDS` | `30` | `exp` / `nbf` 时钟偏移容忍 |

JWT 校验要求：非对称算法白名单、`kid` 必须存在、签名有效、`iss`/`aud` 精确匹配、
`exp`/`sub` 必须存在且有效；`nbf` 可选，存在时必须是整数并校验（未来时间拒绝）。
无效令牌返回 `401 UNAUTHORIZED`；IdP 不可用且本地没有可用 key（或缓存已过 TTL）
时返回 `503 AUTH_UNAVAILABLE`，**绝不回退到 Header、也不使用过期公钥**。

传输安全：`APP_ENV=docker` 且 `AUTH_MODE=oidc_jwt` 时，`OIDC_ISSUER` 与
`OIDC_JWKS_URL` 必须是规范的 HTTPS URL（HTTP 会在启动校验阶段被拒绝）；
`local`/`test` 允许显式使用 HTTP 以对接本地 IdP/测试桩。拉取 JWKS 使用 httpx
默认的证书校验，且不跟随重定向。
本地用户映射只按 `users.external_subject` 精确匹配，不按 username/email 回退、不自动建用户。

### 7.5 LLM 与向量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `LLM_MODE` | `rule` | `rule` 确定性规则实现（测试/评测）；`openai` 兼容端点 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | 兼容 OpenAI 的端点 |
| `OPENAI_API_KEY` | 空 | 为空时 `openai` 模式会降级为规则实现并告警 |
| `OPENAI_MODEL` | `gpt-4o-mini` | 模型名 |
| `LLM_TIMEOUT_SECONDS` | `30` | 单次调用超时 |
| `EMBEDDING_MODE` | `hash` | `hash` 确定性伪向量（离线可用）；`openai` 真实语义向量 |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | `openai` 模式使用的模型 |
| `EMBEDDING_DIM` | `1024` | 向量维度；与 Milvus 集合维度不一致时会拒绝使用 |
| `VECTOR_DB_URI` | `./data/milvus.db` | Milvus Lite 文件路径，或 standalone 的 `http://host:19530` |
| `VECTOR_DB_COLLECTION` | `opspilot_knowledge` | 集合基名；实际集合会按 embedding 类型隔离 |

> 注意：环境变量名**不能**使用 `MILVUS_URI`——`pymilvus` 会在 import 期自动读取它并按 HTTP 地址解析，传本地文件路径会直接报错。

### 7.6 MCP

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MCP_SERVER_URL` | `http://127.0.0.1:8001/mcp` | MCP streamable-http 地址 |
| `MCP_SERVICE_TOKEN` | 空，**必填（强）** | 服务身份令牌（`Authorization: Bearer ...`），只证明调用方是主应用/Worker；无默认值、无测试自动注入 |
| `MCP_USER_TOKEN_SECRET` | 空，**必填（强）** | 用户身份令牌 HMAC 密钥；主应用签发、MCP 独立验签。主应用与 MCP 必须一致 |
| `MCP_USER_TOKEN_TTL_SECONDS` | `300` | 用户令牌有效期（30–3600 秒） |
| `MCP_TIMEOUT_SECONDS` | `10` | MCP 调用超时 |

### 7.7 策略、审批与工作流

| 变量 | 默认值 | 说明 |
|---|---|---|
| `APPROVAL_TTL_HOURS` | `24` | 审批单有效期（1–168 小时） |
| `MAX_CLARIFY_ROUNDS` | `2` | 参数追问上限（0–5） |
| `DUPLICATE_WINDOW_HOURS` | `24` | 重复申请回溯窗口 |
| `BUSINESS_TIMEZONE` | `Asia/Shanghai` | 变更窗口判定时区 |
| `AGENT_RECURSION_LIMIT` | `25` | 单次图执行节点跳转上限，防条件边死循环 |

### 7.8 异步任务与缓存

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TASK_TRIGGER` | `inline` | `inline` 用 FastAPI BackgroundTasks；`celery` 投递到 worker |
| `CELERY_QUEUE` | `opspilot` | Celery 队列名 |
| `APPROVAL_SCAN_SECONDS` | `300` | beat 扫描审批超时的间隔（30–3600 秒） |
| `TASK_LOCK_TTL_SECONDS` | `300` | 兼容保留的旧 Redis 锁配置；当前任务互斥由 PostgreSQL advisory lock 与执行租约决定，不依赖该值 |
| `IDEMPOTENCY_TTL_SECONDS` | `86400` | 提交幂等键 TTL |
| `MEMBER_CACHE_TTL_SECONDS` | `30` | 项目成员缓存 TTL；`0` 表示停用 |
| `PROJECT_CACHE_TTL_SECONDS` | `60` | 项目详情缓存 TTL；`0` 表示停用 |

### 7.9 仅 Docker Compose 使用

| 变量 | 默认值 | 说明 |
|---|---|---|
| `POSTGRES_PASSWORD` | **必填（强）** | 同时用于 postgres 容器初始化、认证健康检查与应用连接；缺少时 `docker compose config` 直接失败 |
| `REDIS_PASSWORD` | **必填（强）** | 同时用于 Redis `--requirepass`、健康检查、应用与 Celery broker/backend |
| `POSTGRES_PORT` / `REDIS_PORT` | `15432` / `16379` | 本地原生应用直连端口 + dev overlay 的 `127.0.0.1` 端口映射；Compose 内部应用固定用 `5432`/`6379` |
| `API_PORT` / `MCP_PORT` / `MILVUS_PORT` | `8000` / `8001` / `19530` | **仅 dev overlay** 的 `127.0.0.1` 端口映射 |
| `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` | 空 | 仅 `--profile milvus` 需要；启用后容器启动会校验非空，不再有 `minioadmin` 弱默认值 |

### 7.10 环境差异与强制校验

| 行为 | `local` | `test` | `docker` |
|---|---|---|---|
| 五类凭证（ADMIN / MCP_SERVICE / MCP_USER / Postgres / Redis） | **全部必填且强校验** | **全部必填且强校验** | **全部必填且强校验** |
| 历史默认值（`dev-admin-token`、`dev-mcp-token`、`dev-mcp-user-secret`、`opspilot` 等） | 拒绝 | 拒绝 | 拒绝 |
| 测试环境自动注入弱令牌 | — | **已删除** | — |
| `AUTH_MODE` | 必填，允许 `dev_header`/`oidc_jwt` | 必填，通常 `dev_header` | **必填且只能是 `oidc_jwt`**；`dev_header` 会被拒绝 |
| 裸头身份 | `AUTH_MODE=dev_header` 时允许 | 同左 | 不允许（OIDC 模式完全忽略 `X-User-Id`） |

五类凭证缺失、过短（< 32 位）、不同字符少于 8 种、含空白/换行/控制字符，或命中历史默认值/常见可猜测模式（如 `password12345678`、`abcdefghijklmnop`、`Admin-Token-2026!` 及其变体）时，`Settings` 校验失败并只报告变量名与规则、不回显值。不强制大小写与符号组合：hex、base64、URL-safe 随机 token 均可通过。`SecretStr` 字段在 repr、异常与健康响应中均被脱敏。生产部署必须使用 `AUTH_MODE=oidc_jwt` 并配置完整的 OIDC 资源服务器参数（详见 [docs/security-boundary.md](docs/security-boundary.md)）。

## 8. 使用示例

### 8.1 提交需求 → 审批 → 执行

```powershell
# 1) 提交需求（X-User-Id 为模拟身份；生产应替换为真实鉴权）
curl.exe -X POST http://127.0.0.1:8000/api/v1/tasks `
  -H "Content-Type: application/json" `
  -H "X-User-Id: 2" `
  -d '{"input_text":"帮我给项目 A 申请一台 2 核 4G 的测试服务器","project_id":1,"client_request_id":"demo-0001"}'

# 2) 查询任务（可能返回 waiting_input / waiting_approval）
curl.exe -H "X-User-Id: 2" http://127.0.0.1:8000/api/v1/tasks/<task_id>

# 3) 审批通过
curl.exe -X POST http://127.0.0.1:8000/api/v1/approvals/<approval_id>/approve `
  -H "Content-Type: application/json" -H "X-User-Id: 1" -d '{"comment":"已核对规范"}'

# 4) 查看执行台账与申请单
curl.exe -H "X-User-Id: 2" http://127.0.0.1:8000/api/v1/tasks/<task_id>/executions
curl.exe -H "X-User-Id: 2" http://127.0.0.1:8000/api/v1/tasks/<task_id>/requests
```

完整的三条业务演示（含审批与结果汇总）见 `scripts/demo.ps1`：

```powershell
powershell -File scripts\demo.ps1
powershell -File scripts\demo.ps1 -SkipDeploy   # 跳过受变更窗口约束的部署业务
```

### 8.2 任务状态

| 状态 | 含义 |
|---|---|
| `queued` | 已受理，等待执行 |
| `running` | 工作流执行中 |
| `waiting_input` | 参数不足，等待用户补充后 `POST /tasks/{id}/clarify` |
| `waiting_approval` | 等待人工审批，`pending` 中带审批单与风险等级 |
| `succeeded` | 执行完成，`result.verified` 表示回读校验结果 |
| `failed` | 失败，`error_code` 区分策略拒绝、审批拒绝、超时、执行异常等 |
| `cancelled` | 已取消 |

### 8.3 错误响应

所有错误统一为：

```json
{
  "code": "QUOTA_EXCEEDED",
  "message": "项目配额不足",
  "request_id": "9f2c…",
  "details": {}
}
```

`request_id` 取自请求头 `X-Request-Id`（缺省自动生成）并回写响应头，与结构化日志一一对应。MCP 工具使用 `{ok, data, error, meta}` 信封，错误码见 [docs/mcp-tools.md](docs/mcp-tools.md)。

## 9. API 参考

统一前缀 `/api/v1`（探针除外）。分页接口返回 `{items, total, limit, offset}`。

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/healthz` | 无 | 存活探针，不依赖外部组件 |
| GET | `/readyz` | 无 | 就绪探针，检查 PostgreSQL 与 Redis |
| GET | `/api/v1/meta` | 无 | 版本、环境、LLM/Embedding 模式、Langfuse 状态 |
| GET | `/api/v1/users` | 用户身份 | 用户列表 |
| GET | `/api/v1/projects`、`/projects/{id}` | 用户身份 | 项目列表 / 详情 |
| GET | `/api/v1/projects/{id}/members` | 用户身份 | 项目成员 |
| GET | `/api/v1/projects/{id}/quotas` | 用户身份 | 配额 limit / used / remaining |
| GET | `/api/v1/resources` | 用户身份 | 资源池，可按项目/类型/状态过滤 |
| GET | `/api/v1/permissions` | 用户身份 | 权限授予记录（`active_only` 可过滤过期） |
| GET | `/api/v1/deployments` | 用户身份 | 部署记录与可用版本 |
| POST | `/api/v1/tasks` | 用户身份 | 提交需求，`202` + 异步执行 |
| GET | `/api/v1/tasks/{id}` | 用户身份 | 任务状态、`pending` 中断载荷、结果 |
| POST | `/api/v1/tasks/{id}/clarify` | 用户身份 | 补充参数并恢复工作流（仅 `waiting_input`） |
| GET | `/api/v1/tasks/{id}/requests` | 用户身份 | 任务产生的申请单 |
| GET | `/api/v1/tasks/{id}/executions` | 用户身份 | 工具执行台账 |
| GET | `/api/v1/requests`、`/requests/{id}` | 用户身份 | 申请记录（仅本人参与的项目） |
| GET | `/api/v1/approvals`、`/approvals/{id}` | 用户身份 | 审批记录 / 详情 |
| POST | `/api/v1/approvals/{id}/approve` | 用户身份 | 审批通过（重复处理 `409`，自审批 `403`） |
| POST | `/api/v1/approvals/{id}/reject` | 用户身份 | 审批拒绝 |
| POST | `/api/v1/admin/seed` | `X-Admin-Token`（且 demo 模式） | 幂等灌入模拟数据；默认关闭时 404 |
| POST | `/api/v1/admin/reset` | `X-Admin-Token`（且 demo 模式） | 清空流程数据，保留主数据与审计；默认关闭时 404 |

OpenAPI 文档：`http://127.0.0.1:8000/docs`（`/openapi.json`）。

## 10. MCP 工具服务

MCP Server 是独立进程，使用官方 `mcp` SDK 的 FastMCP 实现，传输方式为 `streamable-http`，默认监听 `http://127.0.0.1:8001/mcp`，暴露 10 个工具：

| 域 | 工具 | 类型 |
|---|---|---|
| 资源 | `query_resource`、`check_quota` | 只读 |
| 资源 | `create_resource_request` | 写 |
| 权限 | `query_project_members`、`check_permission` | 只读 |
| 权限 | `grant_permission` | 写 |
| 部署 | `query_deployment`、`create_change_request` | 只读 / 写 |
| 部署 | `trigger_deploy` | 写 |
| 审计 | `query_operation_history` | 只读 |

**身份模型（两层）**

1. **服务身份**：传输层校验 `Authorization: Bearer ${MCP_SERVICE_TOKEN}`，只证明调用方是 OpsPilot 主应用或 Worker。
2. **用户身份**：主应用为每次工具调用签发短期 HMAC 用户令牌（`sub`、`tool`、`iat`、`exp`、`jti`、`aud`、`iss`），MCP Server 用共享密钥独立验签；令牌绑定具体工具，读工具的令牌不能用于写工具。

**关键约束**

- 服务端不信任调用方传入的 `project_id` 与 `actor` 关系，一律重新查库校验成员关系与能力（`app/mcp/server/guard.py`）。
- 写工具必须带 `idempotency_key`；同 actor、同入参重放返回首次结果（`meta.replayed=true`），换人或换参返回 `IDEMPOTENCY_KEY_REUSED`。
- `trigger_deploy` 要求变更单已 `approved`，且执行入参必须与已审批的 `payload` 完全一致（`CHANGE_PAYLOAD_MISMATCH` 拒绝），避免“审批 A、执行 B”。
- **执行事实来源**：Agent 的 execute 节点从数据库重新加载 Task 与全部 `op_requests.payload` 构造执行计划，不再使用 checkpoint 中的 `drafts`；`create_resource_request` 完整比较含 `zone` 的资源字段（zone 必须与 env 同空间，且指定 zone 时精确匹配、不回退），`trigger_deploy` 完整比较 `service_name/env/version/rollback_version`（prod 回滚版本必须与审批一致），`grant_permission` 完整比较目标用户、codes 与 expires_at。旧 `RUNNING` 执行台账恢复时不会用“旧 key + 新参数”重试：有成功审计且参数一致时只读对账，否则转人工核对（`EXECUTION_UNKNOWN`）。

```powershell
# 单独启动 MCP 服务
.\.venv\Scripts\python.exe -m uvicorn app.mcp.server.app:create_http_app --factory --port 8001

# 无令牌访问应返回 401
curl.exe -X POST http://127.0.0.1:8001/mcp -H "Content-Type: application/json" -d "{}"
```

工具契约与错误码见 [docs/mcp-tools.md](docs/mcp-tools.md)。

## 11. 知识库与混合检索

- **语料**：`knowledge/` 下四类运维规范（资源、权限、部署、安全），按 `## 章节 / ### 条款` 切分，条款号（如 `RS-001#3.2`）可直接引用。
- **检索**：BM25（jieba 分词，索引落盘 `data/bm25_index.json`）+ Milvus 向量，各取 top-N 后 RRF 融合，并叠加条款号 / 标题 / 类目规则加权。
- **新鲜度**：索引文件带 manifest（版本 + 知识库指纹），语料变化会自动重建；损坏或缺失同样重建。
- **一致性**：集合按 embedding 类型隔离，维度与当前 embedder 不一致时拒绝使用；ingest 会清理已删除文档的旧向量。
- **降级**：向量不可用时退化为纯 BM25 并记录 `vector_reason`，不阻断主流程；`EMBEDDING_MODE=hash` 是词项哈希，不具备语义能力，真实语义检索需 `openai` 模式。

```powershell
python scripts\ingest_kb.py              # 构建 BM25 + 向量（幂等）
python scripts\ingest_kb.py --no-vectors # 仅重建 BM25
python scripts\eval_retrieval.py         # hit@3 / MRR，低于阈值退出码非 0
```

## 12. 异步执行、缓存与可观测性

**触发方式**（`TASK_TRIGGER`）

| 模式 | 行为 | 适用场景 |
|---|---|---|
| `inline` | FastAPI BackgroundTasks 内执行工作流 | 测试、单机演示 |
| `celery` | API 只投递消息，worker 执行图，beat 定时扫描审批超时 | 类生产部署 |

**Redis 用途**

| 键前缀 | 用途 |
|---|---|
| `{prefix}:idem:client_request:*` | 提交幂等快路径，数据库唯一约束兜底 |
| `{prefix}:cache:*` | 项目 / 成员只读缓存，写操作与 seed/reset 主动失效 |

> 任务执行互斥**不在 Redis**：Redis 只承担幂等快路径与只读缓存，故障时不会放行并发执行。

**任务执行互斥、租约与恢复（OPS-004）**

| 机制 | 行为 |
|---|---|
| PostgreSQL advisory lock | 同一任务的图执行全程持有 session 级 advisory lock；Worker 崩溃连接断开时自动释放 |
| 执行租约 | `tasks.lease_owner/lease_token/lease_expires_at` 原子抢占，按 TTL/3 心跳续租；过期后允许其他 Worker 接管 |
| 状态机 | 只有 `queued` + 非 idle action + 版本匹配才能认领；认领同事务置 `running`；续租只对 `running` 生效 |
| fencing | 任务/申请/执行/事件的写入都必须带匹配的 `lease_token`；旧 Worker 抛 `LEASE_LOST` 且零写入 |
| 持久动作 | `tasks.action` + `action_version` 决定本次执行 run / clarify_resume / approval_resume；队列消息只带 `task_id` + `action_version` |
| clarify 令牌 | 每次澄清中断生成一次性 `resume_token`，API 原子接受一次；重复/迟到提交 409，不污染下一轮 |
| checkpoint 对账 | 接管时区分：无 checkpoint 失败；仍在原中断则 resume；已进入下一轮/新中断则投影；resume 已消费则用 None 继续；已到 END 则幂等投影 |
| 恢复扫描 | beat 每 60s 扫描“queued 未投递成功”和“running 租约过期”（先放回 queued），按当前 action 版本重新投递 |
| 租约放弃 | 未正常投影的 running 任务在退出时 `abandon` 回 queued；running 且租约缺失/过期都会被扫描兜底，不会永久卡住 |
| snapshot 读取失败 | checkpoint 读取异常不执行图、不判 failed：任务回 queued，扫描重试；只有“确实没有 checkpoint”才判 `CHECKPOINT_MISSING` |
| 投递失败 | broker 失败不写 failed：保留 queued + action/version，由恢复扫描重投；只有未认领的初始执行异常才允许系统 failed |
| 结果不确定 | MCP 传输中断/超时写入 `executions.status=unknown`，任务失败码 `EXECUTION_UNKNOWN`；`GET /tasks/{id}/executions?status=unknown` 可查询 |
| 终态收尾 | 只有成功 Execution 对应的 Request 可 succeeded；未尝试 Request 为 cancelled；策略阻断为 failed；任务终结时 pending 审批由系统置 cancelled |

历史数据升级时，缺少有效动作的 `running` 会回退为 `queued`（action=run、version=1、清租约；已有非 idle 动作与版本保持不变），
`waiting_input` 会补齐一次性 `clarify_token` 与 `pending.resume_token`，保证升级后可直接
被认领/补充参数；终态任务只清理残留租约，不改变状态。

**Langfuse**：配置 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 后，任务在 Langfuse 中呈现为 `trace → 节点 chain → LLM generation` 树，metadata 带 `task_id` / `user_id` / `project_id`；未配置时自动降级，不发起网络请求。

## 13. 数据库与迁移

- 业务表 13 张：`users`、`projects`、`project_members`、`resources`、`resource_quotas`、`permissions`、`deployments`、`tasks`、`task_events`、`op_requests`、`approvals`、`executions`、`audit_logs`。
- LangGraph Checkpointer 表（`checkpoints` 等）由 `AsyncPostgresSaver` 在运行时创建。
- 枚举使用 `VARCHAR + CHECK` 约束；关键唯一约束包括 `uq_permission_active`、`uq_approval_pending`、`executions.idempotency_key`。

```powershell
python -m alembic upgrade head      # 应用迁移
python -m alembic check             # 检查模型与迁移是否漂移
python -m alembic downgrade base    # 回滚
```

表结构与字段说明见 [docs/database.md](docs/database.md)。

## 14. 测试与质量

```powershell
# 单元测试（不依赖数据库与 Redis）
.\.venv\Scripts\python.exe -m pytest -q -m "not integration"

# 全量测试（集成测试需要 PG/Redis；会自动创建 opspilot_test 库并执行迁移）
.\.venv\Scripts\python.exe scripts\generate_env.py   # 如尚未生成 .env
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis
.\.venv\Scripts\python.exe -m pytest -q

# 覆盖率
.\.venv\Scripts\python.exe -m pytest -q --cov=app --cov-report=term-missing --cov-report=html

# 静态检查
.\.venv\Scripts\ruff check .
.\.venv\Scripts\mypy app
```

约定：

- 测试分为 `unit` 与 `integration`，集成测试通过 `-m integration` 选择；测试库 `opspilot_test` 与开发库隔离，每个用例前清理数据。
- 集成测试连接的是**带认证**的 PostgreSQL / Redis：默认读取 `TEST_DATABASE_URL` / `TEST_REDIS_URL`（未提供时使用 conftest 中的测试地址与强密码占位值）。测试不再依赖或自动注入任何弱默认凭证。
- 连接 Docker 里的认证服务时，可显式提供测试连接串（密码需自行 percent-encode）：

  ```powershell
  $env:TEST_DATABASE_URL = "postgresql+asyncpg://opspilot:<POSTGRES_PASSWORD>@127.0.0.1:15432/opspilot"
  $env:TEST_REDIS_URL = "redis://:<REDIS_PASSWORD>@127.0.0.1:16379/0"
  .\.venv\Scripts\python.exe -m pytest -q
  ```

- `tests/integration/test_compose_env.py` 只调用 `docker compose config` 做静态渲染，不需要 daemon；`tests/integration/test_infrastructure_auth.py` 需要真实的认证 PostgreSQL / Redis（Redis 需要 ACL/requirepass）。环境缺少认证服务时这部分测试会失败，应补齐环境，而不是放宽校验。
- 新增行为必须有对应回归用例；涉及并发/状态机的修改需要覆盖竞争路径。
- `ruff` 规则集见 `pyproject.toml`（`E,F,I,UP,B,SIM,ASYNC`，行宽 100）；`mypy` 开启 `disallow_untyped_defs`。

## 15. Docker Compose 部署

| 服务 | 说明 |
|---|---|
| `postgres` / `redis` | 基础设施，带健康检查 |
| `migrate` | 一次性执行 `alembic upgrade head`，完成后退出 |
| `mcp-server` | MCP 工具服务（8001） |
| `api` | 主应用（8000） |
| `worker` | Celery worker（`--concurrency=2`） |
| `beat` | Celery beat，按 `APPROVAL_SCAN_SECONDS` 扫描审批超时 |
| `etcd` / `minio` / `milvus` | 可选，`--profile milvus` 时启用 |

**默认安全 Compose 与 dev overlay**

- `docker-compose.yml`（默认）：**不发布任何宿主机端口**。适用于生产/网关前置部署，或只在容器内网通过服务名访问。
- `docker-compose.dev.yml`（本地开发 overlay）：只把本地开发需要的端口发布到 `127.0.0.1`（PostgreSQL `15432`、Redis `16379`、API `8000`、MCP `8001`，启用 milvus profile 时 `19530`），并把应用服务改为 `APP_ENV=local` + `AUTH_MODE=dev_header`；仅为 **api** 服务设置 `DEMO_ADMIN_ENABLED=true`，其余服务保持关闭。**必须和主文件一起使用**，不单独运行；默认 Compose 仍是 `docker` + `oidc_jwt` + demo 管理关闭。

**部署步骤（默认安全 Compose）**

```powershell
# 1) 生成强密钥（拒绝覆盖已有 .env，且不回显密钥）
.\.venv\Scripts\python.exe scripts\generate_env.py

# 1.1) 容器部署必须选择 OIDC 模式并配置资源服务器参数：
#      AUTH_MODE=oidc_jwt
#      OIDC_ISSUER=https://<idp>/
#      OIDC_AUDIENCE=<api audience>
#      OIDC_JWKS_URL=https://<idp>/.well-known/jwks.json
#      （dev_header 在 APP_ENV=docker 下会被配置校验拒绝）

# 2) 启动完整栈（migrate 会自动执行迁移；不发布任何宿主机端口）
docker compose up -d --build

# 3) 可选：构建知识库索引（api 与 worker 共享 appdata 卷）
docker compose exec api python scripts/ingest_kb.py

# 4) 可选：Milvus standalone（需要先在 .env 填 MINIO_ROOT_USER / MINIO_ROOT_PASSWORD）
docker compose --profile milvus up -d
#    并把 VECTOR_DB_URI 设为 http://milvus:19530
```

**本地开发（带端口映射）**

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build

# 仅本地演示：dev overlay 的 api 已设置 DEMO_ADMIN_ENABLED=true + APP_ENV=local
docker compose -f docker-compose.yml -f docker-compose.dev.yml exec api python scripts/seed_demo.py
```

`seed_demo.py` 是演示初始化工具，不是生产主数据流程：正式默认部署（`APP_ENV=docker`）不会运行它，脚本自身也会在创建数据库连接前检查 `DEMO_ADMIN_ENABLED=true` 且 `APP_ENV=local|test`，否则非零退出。生产主数据应通过受控的初始化/变更流程提供，而不是执行演示种子。

**从旧环境迁移**

0. **认证模式迁移**：旧版本使用 `ALLOW_HEADER_AUTH`；新版本改为 `AUTH_MODE`。
   生产/容器设为 `oidc_jwt`，并为每个本地用户绑定 IdP 的 `sub`：

   ```sql
   UPDATE users SET external_subject = '<idp-sub>' WHERE id = <local-user-id>;
   ```

   未绑定 `external_subject` 的令牌会被 401 拒绝；系统不会按 username/email 自动匹配，也不会自动建用户。
1. **先备份原 `.env`**：`Copy-Item .env .env.backup-<日期>`（或 `cp .env .env.backup-<日期>`）并确认备份可用；**不要直接删除或覆盖**用户现有的 `.env`。
2. **生成到新路径**：`scripts/generate_env.py` 拒绝覆盖已有文件，因此先生成到临时文件：

   ```powershell
   .\.venv\Scripts\python.exe scripts\generate_env.py --output .env.new
   ```

   然后人工把原 `.env` 中的非秘密配置（`OPENAI_*`、`LANGFUSE_*`、`LLM_MODE`、`VECTOR_DB_URI`、端口等）迁移到 `.env.new`。旧示例中的 `ADMIN_TOKEN=dev-admin-token`、`MCP_SERVICE_TOKEN=dev-mcp-token`、`MCP_USER_TOKEN_SECRET=dev-mcp-user-secret`、`POSTGRES_PASSWORD=opspilot` 与不带密码的 `REDIS_URL` 都会被新的强校验拒绝，必须换成新生成的强值。
3. **核对后替换**：确认 `.env.new` 中五类凭证齐全、非秘密配置已迁移后，再以原子方式替换，并保留备份：

   ```powershell
   Move-Item .env .env.old -Force
   Move-Item .env.new .env
   ```

   启动失败时用 `.env.old` 回滚，逐项排查后再替换。
4. **旧的直接 URL**：如果 `.env` 里保留了 `DATABASE_URL` / `REDIS_URL`，它们会覆盖组件配置。建议改用 `POSTGRES_*` / `REDIS_*` 组件变量；如确需保留 URL，密码必须自行 percent-encode 且通过强校验。
5. **已有 `pgdata` 卷**：PostgreSQL 只在首次初始化空卷时读取 `POSTGRES_PASSWORD`，已有卷**不会**随 `.env` 改密。请在库内执行 `ALTER USER <user> WITH PASSWORD '<新强密码>'` 后再重启；或备份数据后删除卷重新初始化。删除卷会清空全部业务数据，必须先确认备份。
6. **已有 `redisdata` 卷**：Redis 现在强制 `requirepass`。`redisdata` 卷中的 AOF/RDB 只保存数据，不保存密码；因此改密后旧数据仍可读，但所有客户端（应用、Celery、健康检查）必须同步使用新的 `REDIS_PASSWORD`。如使用 ACL 用户，还要保证 `REDIS_USERNAME` 与密码在 Redis 侧已创建。
7. **端口语义**：`POSTGRES_PORT` / `REDIS_PORT` 同时用于两处——本地原生应用通过 `POSTGRES_HOST/REDIS_HOST` 直连时使用该端口；`docker-compose.dev.yml` 也用它做宿主机端口映射。Compose 内部的应用始终使用 `postgres:5432` / `redis:6379`（由主 Compose 固定），不受 `.env` 中这两个变量影响。

验收与运维建议：

- `docker compose ps` 确认 `migrate` 为 `exited (0)`，PostgreSQL、Redis、MCP、API 为 `healthy`，Worker/Beat 为运行中（不配置容易误报的 HTTP 探针）。
- API 与 MCP 均暴露健康检查；`beat` 依赖 Redis，worker 依赖 PostgreSQL / Redis / MCP。
- 数据卷：`pgdata`、`redisdata`、`appdata`（BM25 与 Milvus Lite，api/worker 共享）。
- 生产环境还应：设置 `AUTH_MODE=oidc_jwt` 并配置完整 OIDC 参数、在网关层补限流与 TLS、为 Milvus 使用 standalone 或托管实例；`MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` 使用强随机值。

## 16. 评测

```powershell
python scripts\run_eval.py          # 27 个端到端场景，写入 evals/report.md
python scripts\eval_retrieval.py    # 检索 hit@3 / MRR
```

- 端到端评测覆盖意图识别、项目解析、申请类型、关键槽位、缺失参数、策略决策、风险等级与首个阻断码。
- 评测口径为 `LLM_MODE=rule`（确定性规则实现）+ 场景化证据 + 冻结时间，因此**结果可复现**，但不代表线上大模型的真实效果。
- 检索评测以条款命中为口径，低于阈值时脚本以非 0 退出；报告见 [evals/report.md](evals/report.md)。

## 17. 安全说明

**信任边界**

| 边界 | 当前实现 | 生产要求 |
|---|---|---|
| 用户 → API | `AUTH_MODE=oidc_jwt` 时校验 Bearer JWT（iss/aud/exp/nbf/签名/JWKS）；`dev_header` 模式仅限 local/test | 生产固定 `oidc_jwt`，IdP 使用非对称签名与受控 JWKS |
| API / Worker → MCP | 服务令牌 + 短时用户令牌（HMAC） | 定期轮换密钥，限制网络可达范围 |
| MCP → 业务数据 | 服务端重新校验成员与能力 | 保持“不信任入参”的原则 |
| 管理接口 | 默认不注册；`DEMO_ADMIN_ENABLED=true` 且 local/test 才挂载，并仍要求 `X-Admin-Token` 恒定时间比较 | 生产保持关闭；seed/reset 成功同事务写 SYSTEM 审计，reset 保留历史审计 |

**已落实的控制**

- 策略引擎 fail-closed：证据缺失、规则异常、未知决策一律拒绝建单。
- 审批必达：未审批不得执行；自审批被拒绝；重复审批返回 `409`。
- 幂等：写工具幂等键 + 执行台账 + PostgreSQL advisory lock/租约 fencing，重试不产生双份副作用。
- 越权防护：MCP 侧不信任 `project_id`/`actor`，按库内成员关系与能力校验。
- 一致性防护：资源、权限和部署写工具均完整校验已审批 payload；`zone`、`rollback_version` 等可选业务字段也不能被遗漏或替换，部署与资源分配同时使用数据库行锁串行化。
- 审计：申请、审批、执行、工具调用与失败收尾均留痕。
- 基础设施安全（OPS-002）：五类凭证统一强校验、无弱默认值、`SecretStr` 脱敏；PostgreSQL/Redis 密码由组件变量拼装 URL；默认 Compose 不发布端口，dev overlay 只绑定 `127.0.0.1`；Redis 强制认证并覆盖健康检查、应用与 Celery；PostgreSQL 健康检查执行真实认证查询。

更完整的边界说明见 [docs/security-boundary.md](docs/security-boundary.md)。

## 17.1 CI 质量门禁、健康检查与运行恢复

**CI Job（`.github/workflows/ci.yml`，push / pull_request）**

CI 仅使用 `actions/checkout` 与 `actions/setup-python`，并固定到 40 位 commit SHA；顶层权限只读、无 Repository Secrets、无写 Token。

| Job | 内容 |
|---|---|
| `static-and-unit` | Ruff、`mypy app`、`pytest tests/unit` |
| `integration` | PostgreSQL 16 + 带密码 Redis 7 Service Container；运行完整 `pytest`（含 DDL 迁移测试） |
| `compose-static` | Compose 静态测试、`docker build`（不推送）、默认 Compose 无宿主机端口断言 |
| `compose-smoke` | 隔离项目名 + 临时卷启动 dev overlay，等待 migrate 成功、API/MCP healthy，验证 `/readyz`/`/healthz`，`seed_demo` 连跑两次验证幂等；失败输出 `docker compose ps`/`logs`，只清理本次 CI 栈 |

本地复现：`ruff check app tests scripts migrations`、`mypy app`、`pytest tests/unit -q`、`pytest tests/integration/test_compose_env.py -q`，以及带 `TEST_DATABASE_URL`/`TEST_REDIS_URL` 的完整 `pytest`。常见失败优先看 Job 内的 compose `ps/logs` 与 Service Container healthcheck。

**部署顺序**：生成 `.env` → `migrate` 成功 → postgres/redis healthy → mcp-server healthy → api/worker/beat 启动。`migrate` 是一次性任务（`restart: "no"`），不会被自动重跑。

**liveness vs readiness**：API `/healthz` 只证明进程存活；`/readyz` 才检查 PostgreSQL/Redis，Compose 用 `/readyz` 做 API 健康检查。MCP `/healthz` 是公开存活探针，业务 `/mcp` 仍要求服务令牌。Worker/Beat 没有可靠的 HTTP 探针，不配置 healthcheck，避免误报 8000 端口 unhealthy。

**自动重启**：postgres、redis、mcp-server、api、worker、beat 使用 `restart: unless-stopped`；迁移保持一次性。API/Worker 配置 `stop_grace_period`（30s/60s）以便 SIGTERM 后优雅退出。Beat schedule 持久化在命名卷 `appdata` 的 `/app/data/celerybeat-schedule`。

**依赖降级**：Redis 不可用时 API 仍可提供只读/数据库能力，缓存、幂等快路径与 Celery broker 降级；恢复后连接池与客户端自动重连，缓存按 TTL 自然回填。PostgreSQL 连接池使用 `pool_pre_ping`，断线后新请求自动重建连接。

**Worker 崩溃**：已投递消息由 Celery ack 语义重投；任务租约到期后恢复扫描重新入队，`lease_token` fencing 拒绝旧 Worker 写入；执行台账按槽位复用幂等键，保证不重复副作用。

**备份恢复**：当前尚无 PostgreSQL 备份/恢复脚本，属于下一步 OPS-008；生产升级前需自行做数据库快照。

## 18. 已知限制

- REST API 已支持 OIDC JWT，但仓库不内置身份提供商或用户开通流程；生产需配置 IdP，并先维护 `users.external_subject` 映射。MCP 用户令牌仍为对称 HMAC，短时有效但没有 `jti` 一次性拒绝名单。
- 模拟业务系统：不连接真实云厂商 / K8s，`trigger_deploy` 为同步模拟执行。
- `EMBEDDING_MODE=hash` 不是语义向量；语义检索效果需切换 `openai` 并重新 ingest。
- Milvus Lite 为单进程文件库：API 与 worker 同时写入会互相干扰，生产建议 standalone。
- 审批粒度为整单：不支持部分通过、转交、加签与双人复核。
- 评测数字来自规则实现与冻结场景，不能等同于线上模型指标。
- 尚未提供 PostgreSQL 自动备份与恢复脚本；生产升级前必须自行验证数据库备份和独立恢复流程。

## 19. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动报“ADMIN_TOKEN 使用了已废弃的弱默认值”/“缺失” | `.env` 仍是旧示例值或未配置 | 运行 `scripts/generate_env.py` 生成强凭证，或手动替换后重启 |
| 启动报“MCP_SERVICE_TOKEN/MCP_USER_TOKEN_SECRET 缺失或弱值” | 未配置服务/用户令牌密钥 | 生成强随机值，主应用与 MCP 保持一致 |
| `docker compose config` 报 `POSTGRES_PASSWORD is required` / `REDIS_PASSWORD is required` | 未设置基础设施密码 | 运行生成脚本或设置强密码；不再提供弱默认值 |
| `docker compose up` 后宿主机访问不到端口 | 默认 Compose 不发布端口（设计如此） | 本地开发改用 `-f docker-compose.yml -f docker-compose.dev.yml` |
| Redis / PostgreSQL 认证失败 | 密码变更但服务端未同步（尤其已有 `pgdata` 卷） | 按“从旧环境迁移”处理；不要通过恢复弱密码或空密码绕过校验 |
| 业务接口返回 `401` “缺少 Bearer 令牌” | `AUTH_MODE=oidc_jwt`，但请求没带 `Authorization` | 携带 IdP 签发的 access token；不要把 `X-User-Id` 当成生产身份 |
| 业务接口返回 `503 AUTH_UNAVAILABLE` | JWKS 不可达且本地无缓存 key | 检查 `OIDC_JWKS_URL`/网络；恢复后自动重新拉取，不会回退 Header |
| 启动报 `AUTH_MODE 必须显式设置` | 未配置认证模式 | 本地/测试设为 `dev_header`，docker/生产设为 `oidc_jwt` |
| 启动报 `docker 环境禁止 AUTH_MODE=dev_header` | 容器里使用了可信头模式 | 改用 `oidc_jwt` 并配置 `OIDC_ISSUER/OIDC_AUDIENCE/OIDC_JWKS_URL` |
| `docker compose up` 后 API 反复重启 | 缺少必填密钥或数据库未就绪 | `docker compose logs api`，确认 `migrate` 已成功 |
| Windows 下 Celery 启动即崩 | Prefork 与 Windows 不兼容 | 使用 `--pool=solo` |
| 部署任务提示 `OUT_OF_CHANGE_WINDOW` | 当前不在变更窗口（工作日 10:00–18:00） | 演示可加 `-SkipDeploy`，或以冻结时钟的集成测试验证成功路径 |
| 检索结果缺少新条款 | 索引未重建 | 重新执行 `scripts/ingest_kb.py` |
| 向量检索持续降级 | 集合为空 / 维度不一致 / Milvus 不可用 | 查看 `vector_reason` 日志，重新 ingest 或切换 standalone |
| 端口被占用 | 本机已有 PostgreSQL 5432 / Redis 6379 | 使用默认映射 `15432` / `16379`，或调整 `.env` |
| 管理接口 `403` | `ADMIN_TOKEN` 为空或请求头不匹配 | 配置令牌并携带 `X-Admin-Token` |

## 20. 参与贡献

1. 新建分支：`feat/<scope>`、`fix/<scope>`、`docs/<scope>`。
2. 修改前先阅读相关模块与 `PLAN.md`，保持模块职责与错误码契约不变。
3. 提交前运行：

   ```powershell
   .\.venv\Scripts\ruff check .
   .\.venv\Scripts\mypy app
   .\.venv\Scripts\python.exe -m pytest -q
   ```

4. PR 需说明：变更范围、影响的不变量（策略 / 审批 / 幂等 / 审计）、测试结果、回滚方式。
5. 禁止提交真实密钥、生产数据与 `.env`；涉及数据库结构变更必须附 Alembic 迁移。
6. 功能进度与阶段验收同步更新到 [PLAN.md](PLAN.md)。

## 21. 许可证

本项目基于 [MIT License](LICENSE) 开源。

---

**相关文档**：[架构](docs/architecture.md) · [数据库](docs/database.md) · [工作流](docs/workflow.md) · [MCP 工具](docs/mcp-tools.md) · [安全边界](docs/security-boundary.md) · [技术讲解](docs/technical-guide.md) · [开发进度](PLAN.md)
