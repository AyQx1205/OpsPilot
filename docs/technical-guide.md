# OpsPilot 技术讲解文档

> 面向读者：需要理解本项目设计、验收代码或基于它二次开发的工程师。
> 本文所有描述均对应仓库中的真实实现；与设计稿不一致处会在文中明确标注"实现偏差"。
> 版本：2026-12-12（八阶段全部完成后的代码状态）。

---

## 1. 项目概览

OpsPilot 是一个基于 **LangGraph + MCP** 的智能 DevOps 自动化运维 Agent：用户用自然语言提出运维需求，
系统完成 **意图理解 → 参数补全 → 规范检索 → 只读取证 → 确定性策略判定 → 申请单 → 人工审批 → MCP 执行 → 回读校验 → 审计** 的闭环。

支持三类业务：

| 业务 | 典型输入 | 落地工具 |
|---|---|---|
| 测试资源申请 | 「给项目 A 申请一台 4 核 8G 的测试服务器」 | `create_resource_request` |
| 项目权限申请 | 「给 erin 开通项目 B 的部署权限，只到月底」 | `grant_permission` |
| 部署变更 | 「把项目 B 的 order-service 部署到 staging，版本 v1.4.2」 | `trigger_deploy` |

三条业务共用同一张 `op_requests` 表、同一套审批与执行台账，差异由 `type` 字段和各自的 payload schema 承担。

### 1.1 设计原则

1. **LLM 不能绕过策略**：策略引擎是普通 Python 纯函数，由 `decide` 节点强制调用，`execute` 前再复核一次。
2. **未审批绝不执行**：`execute` 入口断言申请单与审批单状态，失败即中止。
3. **副作用可重放不可重复**：`executions.idempotency_key` 唯一索引 + MCP 写工具同键重放 + DB 咨询锁。
4. **失败即关闭（fail-closed）**：证据缺失、策略异常、配置缺失一律拒绝，而不是"查不到就放行"。
5. **每一步都能验收**：每个阶段都有真实命令与输出记录在 `PLAN.md`，不做"只安装不实现"的技术堆砌。

---

## 2. 整体架构

### 2.1 进程拓扑

```
┌────────────┐    HTTP/JSON     ┌──────────────┐     MCP(streamable-http)    ┌──────────────┐
│ 调用方/前端 │ ───────────────► │  FastAPI API │ ──────────────────────────► │  MCP Server  │
└────────────┘                  │  (8000)      │     只读/写工具 10 个         │  (8001)      │
                                └──────┬───────┘                             └──────┬───────┘
                                       │ 投递 Celery 任务                             │ 独立鉴权/幂等
                                       ▼                                             ▼
                                ┌──────────────┐   消费任务    ┌──────────────┐   ┌──────────┐
                                │ Redis(broker)│ ───────────► │ Celery Worker│   │PostgreSQL│
                                │  + 锁/缓存/幂等│              │ 图执行        │──►│ 业务+审计 │
                                └──────────────┘              └──────┬───────┘   └──────────┘
                                       ▲                             │ LangGraph
                                ┌──────┴───────┐                     │ AsyncPostgresSaver
                                │ Celery Beat  │  审批超时扫描         │
                                └──────────────┘                     ▼
                                                             Langfuse（可选，无 key 降级）
```

- **API 进程**：鉴权、建任务、查询、审批决策；`TASK_TRIGGER=inline` 时也直接跑图（测试/单机）。
- **Worker 进程**：真正执行 LangGraph；每个任务创建独立的 checkpointer、数据库池与 MCP 会话。
- **MCP Server**：独立进程、独立令牌；对每次工具调用重新校验 actor 的项目成员身份与权限码。
- **Beat**：每 `APPROVAL_SCAN_SECONDS`（默认 300s）扫描超时审批。

### 2.2 代码分层

```
app/
├── api/            接入层：deps（身份/DB/Redis/分页）、router、v1 各路由
├── agent/          Agent Runtime：LLM 适配、12 节点、StateGraph、runner
├── mcp/            工具契约 + Server（guard/tools/FastMCP）+ Client（MCPToolClient）
├── rag/            知识加载/切分、BM25、Milvus、RRF 混合检索
├── services/       业务内核：策略引擎、工作流、任务调度、锁/缓存/幂等、种子
├── db/             连接层、ORM（13 表）、仓储、LangGraph 检查点
├── observability/  Langfuse 接入与降级
├── worker/         Celery 应用与任务
├── core/           配置、日志、异常、身份、Redis 封装、时钟、ID、平台兼容
└── schemas/        API DTO 与三类申请单 payload 契约
```

调用方向严格单向：`api → services → db`，`agent` 只通过 `services`（判定/建单/台账）与 `mcp.client`（工具）工作，
不直接写 SQL；`mcp.server` 不依赖 agent。

---

## 3. 核心模块职责与交互

| 模块 | 关键文件 | 职责 | 对外契约 |
|---|---|---|---|
| 接入层 | `app/api/v1/tasks.py`、`approvals.py`、`requests.py`、`catalog.py`、`admin.py` | 参数校验、身份、分页、状态查询、审批决策、缓存失效 | REST + 统一错误结构 |
| 统一身份 | `app/api/deps.py`、`app/core/{security,oidc}.py` | 按 `AUTH_MODE` 解析身份：OIDC JWT 验签 + `external_subject` 映射，或 local/test 的 `X-User-Id`；管理员令牌独立 | FastAPI 依赖 |
| 项目授权 | `app/services/authorization_service.py` | 成员关系、角色、对象归属、可见项目集合；SQL 侧收窄查询 | `AuthorizationService` |
| Agent Runtime | `app/agent/graph.py`、`nodes/*`、`runner.py` | 12 节点状态机、条件边、中断恢复、状态落库 | `run_task` / `resume_*` |
| LLM 适配 | `app/agent/llm/{base,rule_based,openai_compat,factory}.py` | 结构化输出；规则实现保证测试确定性，兼作线上降级 | `LLMClient.structured` |
| 策略引擎 | `app/services/policy_engine.py` | 6 条确定性规则 + 风险分级 + fail-closed 聚合 | 纯函数 `evaluate()` |
| 工作流服务 | `app/services/workflow_service.py` | 取证、建单、审批决策 CAS、执行台账、超时过期 | 供节点与 API 调用 |
| 任务状态 | `app/services/task_service.py` | 把图结果映射到 `tasks`/`task_events` | `apply_graph_result` |
| 调度 | `app/services/task_dispatch.py` | inline / celery 双模式、broker 故障 503、失败落库 | `enqueue_*` |
| 执行租约 | `app/services/lease_service.py` | advisory lock、租约抢占/续租、动作版本、clarify 一次性令牌 | 供 runner/worker/API 调用 |
| Redis 能力 | `app/services/{lock,cache,idempotency}_service.py` | 只读缓存、提交幂等（任务互斥由 PostgreSQL advisory lock + 租约保证，Redis 故障不放行） | 上下文管理器/读写函数 |
| MCP Server | `app/mcp/server/{guard,tools/*,app}.py` | 10 工具、双层鉴权、幂等审计、统一信封 | MCP 工具 |
| MCP Client | `app/mcp/client/manager.py` | 会话复用、信封解析、传输重试 | `call_tool` 返回 data |
| 仓储 | `app/db/repositories/*.py` | 单表/聚合查询、分页、每日单号、重复申请 | 数据访问 |
| 观测 | `app/observability/tracing.py` | LangChain 回调注入、trace metadata、flush、降级 | `Observation` |
| Celery | `app/worker/{celery_app,tasks}.py` | 队列、acks_late、beat 计划、任务体 | `run_workflow` / `expire_approvals` |

### 3.1 一次需求的关键调用链

```
POST /api/v1/tasks
  ├─ 校验用户 / 项目
  ├─ client_request_id? → Redis idem 查询 → DB 唯一约束兜底
  ├─ 建 Task(queued) + commit
  └─ enqueue_run → Celery run_workflow(task_id)

Worker: run_workflow
  └─ run_task(task_id)
       ├─ 任务状态机校验（queued/running 才能首跑；waiting_* 才能恢复）
       ├─ Redis 任务锁 lock:task:{id}
       ├─ build_graph(session_factory=...) → graph.ainvoke
       │    prepare → understand → validate →[clarify]→ retrieve → gather
       │      → decide（策略）→ request（建单）→ approve（interrupt）
       │      → execute（MCP + 台账）→ verify（回读）→ finalize
       └─ apply_graph_result → tasks.status/pending/result + task_event
```

审批恢复：`POST /approvals/{id}/approve` → 校验资格/状态 → CAS 写审批与申请单 → 提交 → `enqueue_resume`
→ worker 用 `Command(resume={decision, approver_id, comment})` 重新进入 `approve` 节点之后的位置。

---

## 4. 技术栈选型依据

| 技术 | 在本项目中的真实用途 | 选型理由 / 替代方案取舍 |
|---|---|---|
| FastAPI | 全部 HTTP 接口、依赖注入身份、OpenAPI 文档 | 原生 async、Pydantic 校验；比 Flask 少一层胶水 |
| Pydantic v2 | 配置校验、payload 契约、LLM 结构化输出目标、DTO | 同一套模型同时服务校验与文档，避免多套定义 |
| SQLAlchemy 2.0 async | 13 张表 ORM、仓储查询、事务边界 | 显式 session/事务，便于把事务边界控制在节点/接口级 |
| asyncpg | 业务连接驱动 | 纯 async、性能好；DDL 由 Alembic 用同步 URL 执行 |
| psycopg3 | 仅用于 LangGraph `AsyncPostgresSaver` | 官方 checkpointer 只支持 psycopg；Windows 需 SelectorEventLoop（见 §8.5） |
| LangChain | LLM 适配层（`ChatOpenAI` + `with_structured_output`）、回调 | 统一 OpenAI 兼容端点；规则实现保证离线确定性 |
| LangGraph | 12 节点状态机、条件边、`interrupt` 中断、`Command(resume)` 恢复、checkpoint | 原生支持 Human-in-the-loop 与断点续跑；自研状态机成本高且易错 |
| MCP（官方 SDK） | 独立工具服务，streamable-http | 真实协议而非"函数调用模拟"，演示价值与可替换性都更好 |
| BM25 + Milvus（Lite） | 混合检索：词法 + 向量，RRF 融合 | BM25 负责条款号/术语精确命中，向量补语义；Lite 零容器便于本地演示 |
| PostgreSQL | 业务数据、审批、执行台账、审计、图状态 | 事务与行锁能力是审批/幂等的基础；JSONB 存 policy_report/payload |
| Redis | Celery broker/backend、任务锁、提交幂等、只读缓存 | 一物多用但键前缀隔离；故障时全部可降级（见 §6.6） |
| Celery + beat | 异步执行工作流、审批超时扫描 | 与 FastAPI 解耦；`acks_late` + 幂等台账保证重投安全 |
| Langfuse | Trace 观测（节点 chain / LLM generation） | 无 key 自动降级，不影响主流程与测试 |
| pytest / pytest-asyncio | 168 项测试（单元 + 集成 + 真实进程冒烟） | 纯函数可单测；集成测试用独立库 `opspilot_test` + Redis 前缀隔离 |
| Docker Compose | 一键起 6 个服务（+ 可选 Milvus profile） | 面试演示与交付的最低成本方案 |

---

## 5. 核心业务流程的技术实现路径

### 5.1 资源申请（最完整的一条）

1. **理解**：`RuleBasedLLM` 用正则抽取 `cpu/memory/disk/count/env` 与项目编码；`validate` 计算 `missing_fields`（如缺 `resource.cpu` → `clarify` 中断追问）。
2. **检索**：`build_query` 把原始文本与已抽取参数拼成查询，`HybridRetriever` 返回 top5 条款（如 `RS-001#3.2`），写入 `policy.cited_chunks`。
3. **取证**：`gather` 并行调用 `check_quota`（配额余量）、`query_project_members`（成员）等只读工具，失败只记 `tool_context.errors`，不阻断。
4. **判定**：`policy_engine.evaluate()` 依次执行 `project_scope → quota → permission → deploy_feasibility → deploy_window → duplicate`；
   资源场景还做 `cpu × count` 与 `memory × count` 的整单折算。
5. **建单**：`request` 节点写 `op_requests(pending_approval)` + `approvals(pending, required_role)` + 审计；同任务同内容幂等复用。
6. **审批**：`approve` 节点 `interrupt()`；API 侧 `SELECT ... FOR UPDATE` + CAS 更新；重复决策 409。
7. **执行**：`execute` 先 `assert_executable`（申请单/审批单必须 approved），再重跑策略；然后逐步骤 `claim_step → MCP 调用 → finish_step`。
8. **回读**：`verify` 调 `query_resource` 确认资源已 `allocated`，写 `verified`。
9. **收尾**：`finalize` 生成中文结论，`apply_graph_result` 更新 `tasks.status/result` 并记 `task_events`。

### 5.2 权限申请

- 规则实现把「开通/授权/授予」识别为权限语义（"部署权限"不会被误判为部署变更）。
- 策略按 **owner 才能授权** 的能力模型校验：`maintainer/developer` 发起授权会被 `ROLE_NOT_ALLOWED`/`ESCALATION_FORBIDDEN` 拒绝。
- 目标用户必须是项目成员（`TARGET_NOT_MEMBER`）；高危码（`deploy.trigger`/`perm.grant`）未写到期时间只提示不阻断（`HIGH_RISK_EXPIRY_MISSING`）。
- 执行走 `grant_permission`；回读时把 `granted ∪ skipped` 都视为"已就绪"，因此幂等重放不会被误判失败。

### 5.3 部署变更

- 校验顺序：项目环境一致（`PROJECT_ENV_MISMATCH`）→ 版本在已构建清单（`VERSION_NOT_BUILDABLE`）→ prod 必须给回滚版本（`ROLLBACK_REQUIRED`）→ 变更窗口（工作日 10:00–18:00，业务时区）→ 冻结期（每月最后一个工作日）。
- 审批人：风险 3 要求 owner，其余 maintainer 及以上。
- 执行走 `trigger_deploy(change_id=<op_request.id>)`；该工具自身会再次校验申请单 `approved`、审批单全部 `approved` 且申请人为 actor，形成第二道闸门。
- 回读 `query_deployment` 的 `current_version` 是否等于目标版本。

---

## 6. 重点功能实现方案

### 6.1 确定性策略引擎（`app/services/policy_engine.py`）

- **纯函数**：输入 `drafts + ProjectFacts + Evidence + now`，输出可 JSON 序列化的报告；不碰数据库、不取系统时间。
- **7 项检查 → 6 条规则 + 输出层分级**：main.md 的"风险等级/审批要求"没有做成独立规则，而是 `_risk_level` 与 `approval_required` 的输出。
- **fail-closed**：证据缺失（`EVIDENCE_MISSING`）、payload 非法、未知类型都算 fatal；任一 fatal → `deny`。
- **可测试性**：27 个评测场景 + 单测覆盖每条规则；时间通过 `FrozenClock` 注入，变更窗口与冻结期可复现。

### 6.2 Human-in-the-loop 与恢复（`nodes/decision.py`、`runner.py`）

- `interrupt()` 之前的代码在恢复时会**重跑**，因此 `approve` 的前半段只读，恢复后才 CAS 写决策。
- 任务的 `status` 是恢复闸门：首跑只允许 `queued/running`，恢复只允许 `waiting_input/waiting_approval/running`；
  完成后再次 resume 直接 `ConflictError`（409），这也是"恢复两次只执行一次"的保证之一。
- `apply_graph_result` 把 `__interrupt__` 的载荷写入 `tasks.pending`，前端/脚本据此展示当前需要人做什么。

### 6.3 幂等执行台账（`workflow_service.claim_step/finish_step`）

1. `pg_advisory_xact_lock(hashtext("execution:{key}"))` 串行化同键并发；
2. 查 `executions`：已 `succeeded` 直接复用响应，不再调工具；
3. 新建/重置为 `running` 后提交，再调用 MCP（同一 `idempotency_key` 随请求下发）；
4. 成功写 `response_payload` 与 `finished_at`，失败写 `error_code`。

**三层防线**：DB 唯一索引 → 执行前查台账 → 咨询锁；MCP 侧同键重放返回首次结果，所以"台账写失败但工具已生效"的重试不会产生第二次副作用。

### 6.4 MCP 工具的权限与幂等（`app/mcp/server/guard.py`）

- **双层鉴权**：传输层校验 `Authorization: Bearer ${MCP_SERVICE_TOKEN}`；业务层用参数里的 `actor` 重新查库，校验"是否项目成员 + 是否具备权限码"。
- **不信任主应用**：即使主应用传了 `project_id`，MCP 也会自己校验 actor 与该项目的成员关系。
- **写工具幂等**：`idempotency_key` 必填；复用 `audit_logs`（`action=mcp.<tool>`，`detail.idempotency_key`）作为幂等台账，同键重放返回 `meta.replayed=true`。
- **统一信封**：`{ok, data, error, meta}`；业务错误不抛协议异常，Agent 侧统一转成 `MCPError`。

### 6.5 RAG 混合检索（`app/rag/`）

- 语料：`knowledge/` 下 12 篇规范，切分为 81 个片段，条款号（`RS-001#3.2`）可被直接引用与加权。
- BM25：jieba 分词，索引落盘 `data/bm25_index.json`；Milvus：Lite 单文件或 standalone（HTTP URI）。
- 融合：两路各取 top20，RRF 后叠加"条款号命中/标题命中/类目匹配"的规则加权。
- 降级：向量库不可用 → 纯 BM25 + 告警；知识库为空 → 返回空列表，策略不受影响（`cited_chunks` 为空）。

### 6.6 异步任务与 Redis 三个职责（`worker/`、`services/*_service.py`）

| 职责 | 键 | 失效/降级策略 |
|---|---|---|
| 提交幂等 | `idem:client_request:{cid}` | TTL 24h；Redis 不可用回落 DB 唯一约束 |
| 任务互斥 | `lock:task:{task_id}` | token + Lua 释放；Redis 异常时降级放行，靠状态机与台账兜底 |
| 只读缓存 | `cache:project:{id}`、`cache:members:{id}` | TTL 30/60s；`admin/seed|reset` 主动失效；Redis 异常直查 DB |

- `TASK_TRIGGER=inline` 用 `BackgroundTasks`（测试/单机），`=celery` 投递 worker；broker 不可用返回 **503** 并把任务落为 `failed/BROKER_UNAVAILABLE`，避免"接口失败但任务永远 queued"。
- 审批超时：beat 每 5 分钟把 `pending` 且过期的审批置 `expired`，写审计，再投递 `{"decision": "timeout"}` 让任务收尾为 `APPROVAL_TIMEOUT`。

### 6.7 观测（`app/observability/tracing.py`）

- 配置了 Langfuse key 时，把 LangChain `CallbackHandler` 作为 graph 的 `callbacks`，一次任务在 Langfuse 中呈现为 `trace → 节点 chain → LLM generation` 树；
- `config.metadata` 注入 `task_id/user_id/project_id` 与 tags，worker 任务结束显式 `flush()`；
- 无 key 或 SDK 初始化失败 → 返回空实现，主流程与测试完全不感知。

---

## 7. 数据模型与状态机

### 7.1 13 张表（`app/db/models/`）

| 组 | 表 |
|---|---|
| 用户与项目 | `users`、`projects`、`project_members` |
| 资源 | `resource_quotas`、`resources` |
| 权限与部署 | `permissions`、`deployments` |
| 流程 | `tasks`、`task_events`、`op_requests`、`approvals`、`executions` |
| 审计 | `audit_logs` |

关键约束：`executions.idempotency_key` 唯一、`approvals` 的"每申请单最多一条 pending"部分唯一索引、`tasks.id` 同时是 LangGraph 的 `thread_id`（UUID）。

`audit_logs` 为 append-only 证据：模拟管理接口 `reset` 只删除流程表（`executions`、`approvals`、`op_requests`、`task_events`、`tasks`），不会删除审计；`seed`/`reset` 成功时在同一事务追加 `admin.seed.completed` / `admin.reset.completed`（SYSTEM，detail 仅计数）。

### 7.2 状态机

```
任务:  queued → running → waiting_input / waiting_approval → succeeded / failed
申请单: draft → pending_approval → approved / rejected / expired → executing → succeeded / failed
审批单: pending → approved / rejected / expired
执行:  running → succeeded / failed（attempt 记录重试次数）
```

状态迁移只发生在 `workflow_service`（审批/台账）与 `task_service`（任务），API 与节点不直接拼状态字符串。

---

## 8. 部署与运行注意事项

### 8.1 本地启动顺序

```powershell
# 先运行 python scripts/generate_env.py 生成带强凭证的 .env
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis
# dev overlay 只把 15432 / 16379 等端口发布到 127.0.0.1
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe scripts\seed_demo.py
.\.venv\Scripts\python.exe scripts\ingest_kb.py
.\.venv\Scripts\python.exe -m uvicorn app.mcp.server.app:create_http_app --factory --port 8001
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --port 8000
# TASK_TRIGGER=celery 时另起 worker 与 beat
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app worker --pool=solo --loglevel=info
.\.venv\Scripts\celery.exe -A app.worker.celery_app:celery_app beat --loglevel=info
```

必须使用 `.venv` 内的解释器（本机裸 `python` 为 `D:\python`，没有项目依赖）。

### 8.2 容器部署

```powershell
docker compose up -d --build                              # 默认安全 Compose：不发布任何宿主机端口
docker compose exec api python scripts/ingest_kb.py       # BM25/Milvus 索引与 worker 共享 appdata 卷
docker compose --profile milvus up -d                     # 可选 standalone Milvus（需 MINIO_ROOT_* 强凭证）
```

`migrate` 服务会在启动时自动执行 `alembic upgrade head`，无需再手工执行一次。默认部署**不执行 seed_demo**：生产主数据应由受控初始化/变更流程提供。`seed_demo.py` 在创建数据库连接前要求 `DEMO_ADMIN_ENABLED=true` 且 `APP_ENV=local|test`，`APP_ENV=docker` 会直接非零退出。

本地开发需要从宿主机访问端口时使用 dev overlay：

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.dev.yml exec api python scripts/seed_demo.py  # 仅本地演示
```

镜像内已包含 `alembic.ini`、`migrations/`、`scripts/`、`knowledge/`，因此上面的命令可直接在容器内执行；
`.dockerignore` 排除了 `.venv`、`data/`、测试与缓存，避免构建上下文过大。

### 8.2.1 健康检查、重启与恢复

- **liveness**：API `/healthz` 只判断进程存活，不依赖外部组件；**readiness**：API `/readyz` 检查 PostgreSQL 与 Redis，Compose 的 api healthcheck 使用 `/readyz`。MCP `/healthz` 是公开存活探针，`/mcp` 业务路径仍要求 `MCP_SERVICE_TOKEN`。
- **重启策略**：postgres、redis、mcp-server、api、worker、beat 为 `restart: unless-stopped`；migrate 为 `restart: "no"`（一次性）。API/Worker 分别配置 30s/60s `stop_grace_period`。
- **Worker/Beat 探针**：两者没有可靠的 HTTP 探针，不再继承 Dockerfile 的 8000 端口 HEALTHCHECK，避免长期 unhealthy；运行状态由 `docker compose ps` 与日志观测。
- **Beat schedule**：持久化到命名卷 `appdata` 的 `/app/data/celerybeat-schedule`，容器重建后不会丢失周期状态。
- **Redis 降级**：Redis 不可用时缓存/幂等快路径与 Celery broker 降级，API 的数据库能力仍在；恢复后客户端自动重连，缓存按 TTL 回填。
- **PostgreSQL 连接池**：`pool_pre_ping` 在取连接时探测，断线后自动重建；`/readyz` 会如实反映数据库不可用。
- **Worker 崩溃**：Celery 重投消息；任务租约过期后恢复扫描重新入队，`lease_token` fencing 拒绝旧 Worker 写入，执行台账按槽位复用幂等键。
- **备份**：当前尚无 PostgreSQL 备份/恢复脚本，下一步为 OPS-008；升级前应自行创建数据库快照。

### 8.3 关键环境变量

| 变量 | 说明 | 默认/注意 |
|---|---|---|
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_USER` / `POSTGRES_DB` | PostgreSQL 组件配置 | 主入口；密码为 `POSTGRES_PASSWORD`（必填强值） |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` / `REDIS_USERNAME` | Redis 组件配置 | 主入口；密码为 `REDIS_PASSWORD`（必填强值），缓存/锁/Celery 共用 |
| `DATABASE_URL` / `REDIS_URL` | 兼容覆盖入口 | 显式给出时优先；密码必须自行 percent-encode 且通过强校验 |
| `ADMIN_TOKEN` / `MCP_SERVICE_TOKEN` / `MCP_USER_TOKEN_SECRET` | 五类凭证中的三类 | 任何环境都必须为非默认强值（≥32 位、≥8 种不同字符，不含空白/控制字符） |
| `DEMO_ADMIN_ENABLED` | 模拟管理接口开关 | 默认 `false`；仅 local/test 可开启，`APP_ENV=docker` 开启会启动失败；关闭时 `/admin/seed`、`/admin/reset` 不注册（404 且不出现在 OpenAPI） |
| `POSTGRES_PASSWORD` / `REDIS_PASSWORD` | 五类凭证中的两类 | 原始密码可含 `@ : / ? # % + =` 等特殊字符，组件变量由程序自动编码；同样需满足 ≥32 位、≥8 种不同字符 |
| `AUTH_MODE` | REST 认证模式 | **必填**：`oidc_jwt`（生产，忽略 `X-User-Id`）或 `dev_header`（仅 local/test） |
| `OIDC_ISSUER` / `OIDC_AUDIENCE` / `OIDC_JWKS_URL` | OIDC 资源服务器参数 | `oidc_jwt` 时必填；docker 强制 HTTPS（HTTP 启动失败），local/test 可显式 HTTP；JWKS 只取该地址，`jku`/`x5u` 忽略 |
| `OIDC_ALGORITHMS` | 非对称算法白名单 | 默认 RS/ES/PS；`none`、`HS*` 会被拒绝 |
| `OIDC_JWKS_TTL_SECONDS` / `OIDC_JWKS_REFRESH_COOLDOWN_SECONDS` | JWKS 缓存与刷新冷却 | 默认 300 / 30；未知 kid 单次刷新，支持 key rotation |
| `TASK_TRIGGER` | `inline` / `celery` | 默认 inline；compose 内为 celery |
| `APPROVAL_SCAN_SECONDS` | beat 扫描间隔 | 默认 300，最小 30 |
| `BUSINESS_TIMEZONE` | 变更窗口时区 | 默认 `Asia/Shanghai`（需要 `tzdata`） |
| `MCP_SERVER_URL` / `MCP_SERVICE_TOKEN` | MCP 端点与令牌 | 两个进程必须一致；无默认值 |
| `LANGFUSE_*` | 观测 | 留空即降级 |
| `LLM_MODE` / `EMBEDDING_MODE` | `rule|openai` / `hash|openai` | 测试与评测固定 `rule`+`hash` |

### 8.4 运行注意事项

1. **端口**：默认 Compose 不发布任何宿主机端口；dev overlay 只把 Postgres 15432、Redis 16379、API 8000、MCP 8001、Milvus 19530 发布到 `127.0.0.1`；本机若已占用需改 `.env`（尤其 `POSTGRES_PORT` / `REDIS_PORT` / `API_PORT` / `MCP_PORT`）。`POSTGRES_PORT` / `REDIS_PORT` 同时供本地原生应用直连与 dev overlay 端口映射使用；**Compose 内部应用固定使用 `postgres:5432` / `redis:6379`**，不受这两个变量影响。
2. **凭证迁移**：旧 `.env` 的弱默认值会被新校验拒绝；`pgdata` 已初始化卷不会跟随 `POSTGRES_PASSWORD` 变更，需在库内改密或备份后重建。详见 README「从旧环境迁移」。
3. **迁移**：`alembic upgrade head` 必须在新库/新容器上先执行；`alembic check` 可校验模型与迁移是否漂移。
4. **索引**：`ingest_kb.py` 幂等，但 Milvus Lite 是**单进程文件锁**——API 与脚本同时跑时，脚本侧 RAG 会降级（日志 `rag.vector_store_unavailable`），不影响审批与执行。
5. **重复演示**：资源会累计占用 `proj-a` 配额；配额耗尽后申请会被 `QUOTA_EXCEEDED` 拒绝，需要备份后重建数据卷（此操作会清空数据，先确认备份）。
5.1 **执行租约与状态机**：`TASK_LEASE_TTL_SECONDS`（默认 60）决定租约过期与心跳间隔（TTL/3）。只有 queued 且 action/version 匹配的任务可被认领，认领同事务置 running；租约过期后恢复扫描先放回 queued 再重投。结果写入必须携带匹配 `lease_token`，旧 Worker 会被拒绝。传输不确定的结果写入 `executions.status=unknown`（可按 `status=unknown` 查询），需人工核对，不会被改写成 failed。
5.2 **失败与投递语义**：broker/投递失败不写 failed，保留 queued + action/version 由恢复扫描重投；已接受 action 的执行异常由持有租约的 runner fenced 收尾。终态收尾只把有成功 Execution 的申请置 succeeded，未尝试申请 cancelled，策略阻断 failed，pending 审批由系统置 cancelled。
5.3 **checkpoint 读取失败**：读取异常不执行图、不判 failed，租约回 queued 由扫描重试；只有确实没有 checkpoint 的恢复动作才判 `CHECKPOINT_MISSING`。历史数据升级会自动修复 running→queued、waiting_input 的 clarify token。
6. **变更窗口**：部署业务在工作日 10:00–18:00 之外、以及每月最后一个工作日会被拒绝，这是预期行为而非故障。
7. **Windows 事件循环**：psycopg 异步要求 SelectorEventLoop。`app/__init__.py` 在导入时切策略；uvicorn 自建 Proactor 循环时由
   `app/core/compat.py::run_with_compatible_loop` 把工作流放到独立 Selector 循环执行。
8. **Celery on Windows**：worker 必须 `--pool=solo`；Linux/Docker 可用 prefork（compose 用 `-c 2`）。
9. **日志**：JSON 结构化日志，`request_id`/`task_id` 通过 contextvar 注入；MCP 与 worker 各自独立日志流。

---

## 9. 本次质量与功能校验结论

### 9.1 自动化校验（真实执行）

| 检查项 | 命令 | 结果 |
|---|---|---|
| 语法/风格 | `ruff check .` | All checks passed |
| 类型 | `mypy app` | Success，104 个源文件 |
| 依赖一致性 | `pip check` | No broken requirements |
| 字节码编译 | `python -m compileall app scripts` | 无错误 |
| 模块可导入 | 遍历 `app.*` 共 103 个模块 | 0 失败 |
| 测试 | `pytest -q` | **168 passed** |
| 覆盖率 | `pytest -q --cov=app` | **83%**（策略引擎 92%、工作流服务 86%、worker 100%） |
| Compose | `docker compose config --quiet` | 通过（含 `--profile milvus`） |
| 评测 | `scripts/run_eval.py` | 27/27，8 项指标 100% |
| 检索评测 | `scripts/eval_retrieval.py` | hit@3 / MRR 达标（阶段四记录） |

### 9.2 本轮发现并修复的问题

| # | 问题 | 影响 | 修复 |
|---|---|---|---|
| 1 | Docker 镜像只 COPY 了 `pyproject/README/app`，缺 `alembic.ini`、`migrations/`、`scripts/`、`knowledge/` | README 中的容器内迁移/种子/索引命令会直接失败，RAG 读不到知识库 | Dockerfile 补齐 COPY；新增 `.dockerignore` 控制上下文 |
| 2 | celery 模式下 broker 不可用：接口 503，但任务行永久 `queued`，且幂等键使重试始终返回该"僵尸任务" | 任务无法重跑、状态误导 | `create_task`/`clarify`/`approve` 捕获 `ServiceUnavailableError`，把任务落为 `failed/BROKER_UNAVAILABLE|RESUME_ERROR`；新增回归测试 |
| 3 | `check_quota` 未按 `count` 折算 CPU/内存，与 `create_resource_request` 口径不一致 | 多台申请时预检显示"可行"，写入时才被拒（或反过来） | 统一为"单机规格 × 数量"；补充断言（4×4 核 > 剩余 8 核 → fits=false） |

另：阶段八已修复"权限回读在幂等重放（`skipped`）时误判失败"，本轮复核仍生效。

### 9.3 需求-实现对照（main.md）

| 要求 | 实现位置 | 结论 |
|---|---|---|
| 三类业务、自然语言入口 | `agent/nodes/*`、`services/policy_engine.py` | ✅ |
| LangChain 模型接入 / Prompt / 结构化输出 | `agent/llm/*`、`agent/prompts/*` | ✅（真实模型未联调，见 9.4） |
| LangGraph 编排 / 条件边 / 检查点 / 中断恢复 | `agent/graph.py`、`runner.py`、`db/checkpoint.py` | ✅ |
| RAG：加载/切分/BM25/Milvus/混合/排序/注入 | `rag/*`、`nodes/context.py` | ✅ |
| MCP：独立 Server + 10 工具 + 权限校验 | `mcp/*` | ✅ |
| 确定性策略：6 类检查 + 风险/审批判定 | `services/policy_engine.py` | ✅（7 项检查合并为 6 规则 + 输出分级） |
| HITL：待审批/通过/拒绝/意见/超时/恢复 | `nodes/decision.py`、`api/v1/approvals.py`、`worker/tasks.py` | ✅ |
| 工程化：PG/Redis/Celery/Compose/pytest/Langfuse | `db/`、`services/`、`worker/`、`docker-compose.yml`、`observability/` | ✅ |
| 交付物：README/架构图/DB 说明/API 文档/MCP 说明/代码/评测/演示 | `README.md`、`docs/*`、`evals/`、`scripts/demo.ps1` | ✅ |

### 9.4 已知限制（如实记录）

1. REST 认证已支持 OIDC JWT（`AUTH_MODE=oidc_jwt`）；`dev_header` 仅为 local/test 的开发态方案。JWT 主体需预先在 `users.external_subject` 绑定，不自动建用户。
2. 真实 LLM（OpenAI 兼容）与 Langfuse 云端未联调（无 key），仅验证规则实现与降级路径。
3. Milvus Lite 单进程文件锁；多进程同时检索会降级为 BM25。
4. 审批是"整单"粒度，不支持部分通过、转交、加签。
5. 重复申请窗口内（24h）同内容直接拒绝，未提供"撤销后立即重提"的例外。
6. 部分成功后整单重试会被 `assert_executable` 拦住（fail-closed 取舍），需重新提交需求。
7. Compose 全栈由 CI 的隔离项目/临时卷冒烟验证；本地开发机若无 Docker daemon 需自备隔离环境。`--profile milvus` 首次启动较慢。
8. 未实现 `/tasks/{id}/events`、`/tasks/{id}/cancel`、`/audit-logs` 查询接口（审计已写入）。
9. 覆盖率未接入 CI 门槛（只有 Ruff/Mypy/单元/集成/Compose 静态与冒烟门禁）。
10. 尚无 PostgreSQL 备份/恢复脚本，计划由 OPS-008 补齐；升级前需自行做数据库快照。

---

## 10. 附录：常用命令与文件速查

```powershell
# 测试与质量
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -q --cov=app --cov-report=term-missing
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy app

# 数据与检索
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic check
# 演示种子：仅 DEMO_ADMIN_ENABLED=true + APP_ENV=local|test；docker 会非零退出
.\.venv\Scripts\python.exe scripts\seed_demo.py
.\.venv\Scripts\python.exe scripts\ingest_kb.py
.\.venv\Scripts\python.exe scripts\eval_retrieval.py
.\.venv\Scripts\python.exe scripts\run_eval.py

# 运维
.\.venv\Scripts\python.exe scripts\expire_approvals.py --resume
.\.venv\Scripts\python.exe scripts\export_graph.py
powershell -File scripts\demo.ps1
```

| 想知道什么 | 看哪里 |
|---|---|
| 架构与决策 | `docs/architecture.md` |
| 数据库设计 | `docs/database.md` |
| 状态机与 HITL 细节 | `docs/workflow.md` |
| MCP 工具契约 | `docs/mcp-tools.md` |
| 进度与每阶段真实输出 | `PLAN.md` |
| 评测指标 | `evals/report.md` |
| 工作流图 | `docs/graph.png` |
