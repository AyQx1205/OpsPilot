# OpsPilot

基于 **LangGraph + MCP** 的智能 DevOps 自动化运维 Agent 平台。工程师用自然语言提出运维需求，Agent 完成意图理解、参数补全、规范检索、工具调用、确定性策略校验、人工审批和操作执行，并把全过程写入审计。

支持三类业务：测试环境资源申请、项目权限申请、部署变更申请。初期对接自建的模拟资源/权限/部署系统，不连接真实云厂商。

## 当前进度

| 阶段 | 内容 | 状态 |
|---|---|---|
| 一 | 项目初始化与基础架构（配置、日志、异常、身份、健康检查、Compose） | ✅ 已完成 |
| 二 | 数据库与模拟业务系统（13 张表、Alembic、仓储、种子数据、只读查询 API） | ✅ 已完成 |
| 三 | LangChain + LangGraph（LLM 抽象、12 节点状态机、Postgres 检查点） | ✅ 已完成 |
| 四 | RAG 知识库（12 篇规范、BM25 + Milvus 混合检索、检索评测） | ✅ 已完成 |
| 五 | MCP 工具服务（FastMCP + streamable-http、10 个工具、越权/幂等/审计、gather 接入真实工具） | ✅ 已完成 |
| 六 | 策略引擎与人工审批（6 条规则 + fail-closed、审批 API、执行幂等台账、审批超时） | ✅ 已完成 |
| 七 | Redis + Celery（worker/beat、触发方式切换、幂等键、分布式锁、只读缓存） | ✅ 已完成 |
| 八 | Langfuse、评测与交付（Trace、27 场景评测、完整 compose、演示脚本） | ✅ 已完成 |

详细设计见 `docs/`，开发进度与阶段验收记录见 [PLAN.md](PLAN.md)，完整技术讲解见 [docs/technical-guide.md](docs/technical-guide.md)。

## 技术栈

FastAPI · Pydantic v2 · SQLAlchemy 2.0(async) · PostgreSQL · Redis · LangChain · LangGraph · MCP · BM25 · Milvus · Celery · Langfuse · pytest · Docker Compose

## 本地启动

前置：Python 3.12+、Docker。

```powershell
# 1. 依赖（建议虚拟环境）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 2. 配置
Copy-Item .env.example .env

# 3. 基础设施（宿主端口 15432 / 16379，避免与本机已装的 PostgreSQL:5432、Redis:6379 冲突）
docker compose up -d postgres redis

# 4. 建表与种子数据（种子幂等，可重复执行）
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts\seed_demo.py

# 5. 构建知识库索引（BM25 + 向量，幂等）
.\.venv\Scripts\python.exe scripts\ingest_kb.py

# 6. 启动 MCP 工具服务（独立进程，默认 127.0.0.1:8001/mcp）
.\.venv\Scripts\python.exe -m uvicorn app.mcp.server.app:create_http_app --factory --reload --port 8001

# 7. 启动主应用（应用工厂模式，必须带 --factory）
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --reload

# 8. 异步执行（TASK_TRIGGER=celery 时需要；Windows 必须 --pool=solo）
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app worker --pool=solo --loglevel=info
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app beat --loglevel=info

# 9. 验证
curl http://127.0.0.1:8000/healthz
curl http://127.0.0.1:8000/readyz
curl -H "X-User-Id: 1" http://127.0.0.1:8000/api/v1/projects
```

> `TASK_TRIGGER=inline` 时不需要 worker/beat，工作流在 API 进程的 BackgroundTasks 里执行（测试与单机演示用）；`=celery` 时 API 只投递消息，图由 worker 执行。

## 当前可用接口

| 方法 | 路径 | 说明 | 鉴权 |
|---|---|---|---|
| GET | `/healthz` `/readyz` | 存活 / 就绪探针 | 无 |
| GET | `/api/v1/meta` | 版本与运行模式 | 无 |
| GET | `/api/v1/users` | 用户列表（分页） | `X-User-Id` |
| GET | `/api/v1/projects` `/projects/{id}` | 项目列表 / 详情 | `X-User-Id` |
| GET | `/api/v1/projects/{id}/members` | 项目成员 | `X-User-Id` |
| GET | `/api/v1/projects/{id}/quotas` | 配额 limit / used / remaining | `X-User-Id` |
| GET | `/api/v1/resources` | 资源池（按项目/类型/状态过滤） | `X-User-Id` |
| GET | `/api/v1/permissions` | 权限授予记录（`active_only` 过滤过期） | `X-User-Id` |
| GET | `/api/v1/deployments` | 部署记录与可用版本 | `X-User-Id` |
| POST | `/api/v1/tasks` | 提交运维需求，202 + 异步执行工作流 | `X-User-Id` |
| GET | `/api/v1/tasks/{id}` | 任务状态与中断载荷（澄清 / 审批） | `X-User-Id` |
| POST | `/api/v1/tasks/{id}/clarify` | 补充参数后恢复工作流 | `X-User-Id` |
| GET | `/api/v1/tasks/{id}/requests` `/executions` | 任务的申请单 / 工具执行台账 | `X-User-Id` |
| GET | `/api/v1/requests` `/requests/{id}` | 申请记录（仅本人参与的项目） | `X-User-Id` |
| GET | `/api/v1/approvals` `/approvals/{id}` | 审批记录 / 详情 | `X-User-Id` |
| POST | `/api/v1/approvals/{id}/approve` `/reject` | 审批通过 / 拒绝（重复处理 409） | `X-User-Id` |
| POST | `/api/v1/admin/seed` | 幂等灌入模拟数据 | `X-Admin-Token` |
| POST | `/api/v1/admin/reset` | 清空流程/审计数据（保留主数据） | `X-Admin-Token` |

接口文档：http://127.0.0.1:8000/docs

> 使用应用工厂而非模块级 `app` 变量，是为了让测试能注入独立配置，避免 import 阶段强制读取环境变量。

## 目录结构

```
app/
  api/            接口层（deps 依赖、router 汇总、v1 各业务路由）
  agent/          LLM 适配、提示词、12 个节点、状态机、执行入口 runner
  mcp/            工具契约（schemas）、MCP Server（守卫/工具/FastMCP 装配）、MCP 客户端
  rag/            知识加载与切分、BM25、Milvus、RRF 混合检索
  core/           配置、日志、异常、身份、Redis 封装、时钟、ID、平台兼容
  db/             连接层、ORM 模型、仓储、LangGraph 检查点
  observability/  Langfuse Trace 接入（无 key 自动降级）
  services/       策略引擎、工作流、任务调度、缓存/锁/幂等、种子数据
  worker/         Celery 应用与任务（run_workflow / expire_approvals）
  schemas/        API DTO 与三类申请单 payload 契约
knowledge/        四类运维规范（resource / permission / deploy / security），带条款号
evals/            27 个端到端评测场景 + 指标报告（report.md）；另有检索评测用例
docs/             架构、数据库、工作流、MCP 工具设计、工作流图（graph.png）
scripts/          种子数据、知识库 ingest、检索/端到端评测、图导出、审批超时、演示脚本
tests/            unit（纯函数/路由）/ integration（依赖 PG、Redis、Milvus）
```

工作流图：`docs/graph.png`（由 `python scripts/export_graph.py` 生成）。

审批超时：`python scripts/expire_approvals.py --resume`；celery 模式下由 beat 每 `APPROVAL_SCAN_SECONDS` 自动执行。

## MCP 工具服务

独立的 MCP Server 进程（`streamable-http`，默认 `http://127.0.0.1:8001/mcp`），用官方 `mcp` SDK 的 FastMCP 实现，暴露 10 个工具：

| 域 | 工具 |
|---|---|
| 资源 | `query_resource`、`check_quota`、`create_resource_request`（写） |
| 权限 | `query_project_members`、`check_permission`、`grant_permission`（写） |
| 部署 | `query_deployment`、`create_change_request`（写）、`trigger_deploy`（写） |
| 审计 | `query_operation_history` |

防护要点：

1. **双层鉴权**：传输层校验 `Authorization: Bearer ${MCP_SERVICE_TOKEN}`；业务层每个工具强制 `actor`，服务端独立查库校验"该用户是不是该项目成员、有没有这个权限码"，不信任主应用传来的 `project_id`。
2. **不信任直接调用**：`trigger_deploy` 要求 `change_id` 已处于 `approved`，即使模型被诱导直接调工具也会被拒（`CHANGE_NOT_APPROVED`）。
3. **写工具幂等**：必须带 `idempotency_key`，同键重放返回首次结果（`meta.replayed=true`），不会产生第二条副作用；台账落在 `audit_logs` 并用 `pg_advisory_xact_lock` 串行化。
4. **统一返回**：`{ok, data, error, meta}`，失败也走正常返回，Agent 侧统一处理；错误码见 [docs/mcp-tools.md](docs/mcp-tools.md)。

Agent 的 `gather` 节点已接入真实只读工具（配额、部署、成员、已有权限），失败只降级为"无上下文"并告警，不阻断主流程。

```powershell
# 单独验证 MCP 服务
curl -X POST http://127.0.0.1:8001/mcp -H "Authorization: Bearer dev-mcp-token" -H "Content-Type: application/json" -d "{}"
# 401 说明令牌校验生效；正常调用请用 MCP 客户端（见 tests/integration/test_mcp_protocol.py）
```

## 知识库与检索

- 语料：`knowledge/` 下 12 篇 Markdown，按 `## 章节 / ### 条款` 切成 81 个片段，条款号（如 `RS-001#3.2`）可直接引用。
- 索引：BM25（jieba 分词，落盘到 `data/bm25_index.json`）+ Milvus 向量（默认 Lite 单文件 `data/milvus.db`）。
- 融合：两路各取 top20，RRF 融合后叠加规则加权（条款号命中 +1.0、标题命中 +0.3、类目匹配 +0.2）。
- 降级：Milvus 不可用时自动退化为纯 BM25 并打告警，不阻断主流程。

```powershell
python scripts\ingest_kb.py          # 重建索引（upsert 幂等）
python scripts\ingest_kb.py --no-vectors
python scripts\eval_retrieval.py     # hit@3 / MRR，低于 0.8 退出码非 0
```

## 异步任务、观测与评测

**触发方式**（`TASK_TRIGGER`）：

| 模式 | 说明 |
|---|---|
| `inline` | FastAPI `BackgroundTasks` 内执行工作流，无需 worker（测试/单机） |
| `celery` | API 只投递消息，`worker` 执行图；`beat` 每 5 分钟扫描审批超时 |

```powershell
# celery 模式（Windows 必须 --pool=solo）
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app worker --pool=solo --loglevel=info
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app beat --loglevel=info
```

**Langfuse**：配置 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 后，`runner` 会把 LangChain 回调注入图执行，
一个任务在 Langfuse 中呈现为 `trace → 节点 chain → LLM generation` 树，metadata 带 `task_id`/`user_id`/`project_id`。
未配置时自动降级为空实现，**不发起任何网络请求**，测试与本地开发不需要 Langfuse。

**评测**（确定性，无需数据库/网络）：

```powershell
.\.venv\Scripts\python.exe scripts\run_eval.py          # 27 场景，写 evals/report.md
.\.venv\Scripts\python.exe scripts\eval_retrieval.py    # 检索 hit@3 / MRR
```

报告指标：意图识别、项目解析、申请类型、关键槽位、缺失参数、策略决策、风险等级、首个阻断码。
口径为 `LLM_MODE=rule`（规则实现），证据与时间由场景给定，因此结果可复现。

**覆盖率**：

```powershell
.\.venv\Scripts\python.exe -m pytest -q --cov=app --cov-report=term-missing --cov-report=html
```

## 部署与演示

```powershell
# 完整栈（api + mcp + worker + beat + postgres + redis）
docker compose up -d --build
docker compose exec api python -m alembic upgrade head
docker compose exec api python scripts/seed_demo.py
docker compose exec api python scripts/ingest_kb.py   # 构建 BM25/向量索引（与 worker 共享 appdata 卷）

# 可选：Milvus standalone（默认用容器内 Milvus Lite 文件，无需额外容器）
docker compose --profile milvus up -d
# 同时把 .env 的 VECTOR_DB_URI 设为 http://milvus:19530

# 端到端演示：资源申请 → 权限申请 → 部署变更（各含审批与执行）
powershell -File scripts\demo.ps1
powershell -File scripts\demo.ps1 -SkipDeploy    # 跳过受变更窗口约束的部署业务
```

> 部署变更受变更窗口约束（工作日 10:00–18:00，每月最后一个工作日冻结）。窗口外执行演示时，
> 第三条业务会被策略拒绝并打印 `OUT_OF_CHANGE_WINDOW`，这是**预期行为**，脚本不会失败。

## 错误响应约定

所有错误统一为：

```json
{ "code": "QUOTA_EXCEEDED", "message": "...", "request_id": "...", "details": {} }
```

`request_id` 取自请求头 `X-Request-Id`（缺省自动生成），并回写到响应头，与日志一一对应。

## 安全说明（开发态）

- 身份使用可信请求头 `X-User-Id`，管理员接口另需 `X-Admin-Token`。**这是开发态简化方案**，生产必须替换为 JWT/OIDC。
- 密钥只来自环境变量，`.env` 不入库。
- 模拟系统与生产环境隔离：全部数据为本地造数，不含真实凭据。

## 明确不做

前端页面、SSE/WebSocket 流式、双人复核、真实 K8s/云厂商接入、多租户、组织架构树、审批流程编排、LLM 重排、K8s 部署清单。
