# OpsPilot 总体架构设计

> 版本 v1.0（设计稿，待确认）。本文档对应 main.md 第九节第 2、3、4、5 项。

## 1. 范围界定

### 1.1 做（一个月内交付）
- 三条业务：测试环境资源申请、项目权限申请、部署变更申请。
- 自然语言入口 → 意图识别 → 参数提取与补全 → 知识检索 → 只读预检 → 确定性策略判定 → 申请单 → 人工审批 → 执行 → 回读验证 → 审计。
- 真实 MCP 协议（独立进程）、真实 Milvus 向量检索 + 真实 BM25 混合检索、真实 Redis 缓存/幂等/锁、真实 Celery 异步执行、真实 PostgreSQL 持久化、真实 Langfuse Trace。

### 1.2 不做（明确裁剪，避免范围失控）
- 不接真实云厂商、真实 K8s、真实 CI/CD，全部为自建模拟系统。
- 不做前端页面；演示走 OpenAPI/Swagger + `scripts/demo.ps1` 脚本。
- 不做 SSO/JWT/OAuth2 完整体系；开发态用可信身份头（见 8.1）。
- 不做多租户、组织架构树、细粒度 RBAC 管理后台、双人复核、审批流程编排器。
- 不做微服务拆分；MCP Server 是唯一独立进程，其余为模块化单体。

## 2. 分层架构

```
┌───────────────────────────────────────────────────────────────────────┐
│ 接入层  FastAPI (app/api)                                             │
│  任务 / 申请单 / 审批 / 审计 / 只读查询 / 模拟系统管理                │
└───────────────┬───────────────────────────────────────────────────────┘
                │ 只做参数校验、身份解析、幂等入队，不含业务判定
┌───────────────▼───────────────────────────────────────────────────────┐
│ 编排层  Celery (app/tasks)                                            │
│  run_task / resume_task / expire_approvals（beat）                     │
└───────────────┬───────────────────────────────────────────────────────┘
                │ asyncio.run(...)  → 一次任务一次事件循环
┌───────────────▼───────────────────────────────────────────────────────┐
│ Agent 层  LangGraph (app/agent)                                       │
│  prepare → understand → validate ↔ clarify → retrieve → gather        │
│  → decide → request → approve(interrupt) → execute → verify → finalize│
│  StateGraph + AsyncPostgresSaver(checkpointer) + interrupt/Command    │
└──┬─────────────────┬───────────────────┬──────────────────┬───────────┘
   │ LangChain 结构化  │ 混合检索          │ 确定性规则        │ MCP Client
┌──▼──────────┐ ┌────▼─────────────┐ ┌───▼───────────┐ ┌────▼────────────┐
│ LLM 适配层  │ │ RAG (app/rag)    │ │ Policy Engine │ │ MCP Server 进程 │
│ OpenAI 兼容 │ │ BM25 + Milvus    │ │ (app/policy)  │ │ (app/mcp/server)│
│ + 规则兜底  │ │ RRF 融合 + 重排  │ │ 纯 Python     │ │ 10 个工具       │
└─────────────┘ └────┬─────────────┘ └───────┬───────┘ └────┬────────────┘
                     │                       │              │
              ┌──────▼───────┐        ┌──────▼───────┐ ┌────▼──────────┐
              │ Milvus/Lite  │        │ 业务服务层    │ │ 业务服务层     │
              │ 向量库       │        │ (app/services)│ │ 同一套仓储     │
              └──────────────┘        └──────┬───────┘ └────┬──────────┘
                                             │              │
                                        ┌────▼──────────────▼────┐
                                        │ PostgreSQL + Redis     │
                                        └────────────────────────┘
```

进程拓扑（docker compose）：

| 服务 | 端口 | 职责 | 是否必需 |
|---|---|---|---|
| api | 8000 | FastAPI，含模拟系统只读/管理接口 | 必需 |
| worker | - | Celery worker（prefork，并发 2） | 必需 |
| beat | - | Celery beat，审批超时扫描 | 必需 |
| mcp-server | 8001 | FastMCP，streamable-http 传输 | 必需 |
| postgres | 5432 | 业务库 + LangGraph checkpointer（独立 schema） | 必需 |
| redis | 6379 | 缓存、幂等键、分布式锁、Celery broker | 必需 |
| milvus | 19530 | 向量库（profile 可选，默认用 Milvus Lite） | 可选 |
| langfuse | - | 观测（默认用云端，不自建） | 可选 |

## 3. 技术栈的真实用途

| 技术 | 具体用途（落在哪个文件/环节） | 不用会怎样 |
|---|---|---|
| Python 3.12 | 全项目，使用 `match`/类型别名/`TaskGroup` | - |
| FastAPI | 接入层全部接口、OpenAPI 文档、依赖注入身份 | 无法提供任务/审批 API |
| Pydantic v2 | 所有出入参、LLM 结构化输出 schema、MCP 工具入参 | 参数校验与结构化输出无依据 |
| SQLAlchemy 2.0 (async) | `app/db/models` 声明式模型 + `repositories` 异步仓储 | 无持久化 |
| LangChain | 模型接入、Prompt 模板、`with_structured_output`、消息组装、Langfuse CallbackHandler | 手写 JSON 解析易碎 |
| LangGraph | 12 节点状态机、条件边、`interrupt` 审批、`Command(resume)` 恢复、AsyncPostgresSaver 持久化 | 无法中断恢复/无法回放 |
| MCP | 独立 FastMCP Server 暴露 10 个工具；客户端 `ClientSession` 真实协议调用 | 工具调用退化为函数调用，失去工程价值 |
| RAG | `knowledge/` 四类规范 → 切分 → 检索 → 注入 `understand`/`decide` 上下文 | 无法给出规范依据 |
| BM25 | `app/rag/bm25_index.py`，jieba 分词 + BM25Okapi，覆盖条款号/专有名词精确命中 | 纯向量检索对"CPU 配额上限 16 核"这类精确串召回差 |
| Milvus | `app/rag/milvus_store.py`，真实 collection + 向量检索（Lite 或 standalone） | 无语义召回 |
| PostgreSQL | 13 张业务表 + `langgraph` schema（checkpointer） | 无业务事实与审计 |
| Redis | ①`idem:task:{client_request_id}` 幂等 ②`lock:exec:{key}` 防并发重复执行 ③只读查询缓存（配额/成员，TTL 60s）④Celery broker/result | 重复提交与并发恢复无法防护 |
| Celery | `run_task`/`resume_task` 异步执行；beat 每 5 分钟扫描审批超时 | 长任务阻塞 HTTP |
| Docker Compose | 一键起全部依赖 + 应用镜像 | 环境不可复现 |
| pytest | 单测/集成/端到端三层 + 评测用例 | 无法验收 |
| Langfuse | 每次任务一条 trace：LangChain LLM span + 节点 span + 工具 span + 检索 span | 无观测，问题不可定位 |

## 4. 关键设计决策（ADR 摘要）

**D1 策略引擎放在应用内核，不放 MCP Server。**
策略判定是"是否允许执行"的唯一裁决点。若做成 MCP 工具，LLM 可以选择不调用它从而绕过。因此 `app/services/policy_engine.py` 是普通 Python 模块（纯函数），由 `decide` 节点强制调用，`execute` 节点在执行前再跑一次（防止审批期间状态变化）。MCP 工具内部只做**工具级越权校验**（actor 是否为项目成员、是否有该权限码），构成第二道防线。

**D2 模拟业务系统 = 同一 PostgreSQL + 共享仓储层，不做额外 HTTP 跳转。**
MCP Server 是独立进程，通过 `app/db/repositories` 直接读写业务表。理由：少一跳网络、少一套错误处理、一个月内可控；同时 MCP 协议边界是真实的（独立进程 + HTTP 传输）。另在主应用暴露 `/api/v1/admin/*` 与只读查询接口用于演示和排障。

**D3 申请单统一为 `op_requests` + `payload JSONB`，而不是三张表。**
三类业务共享同一状态机（draft→pending_approval→approved→executing→succeeded/failed），统一表让审批、幂等、审计只需实现一次；类型差异由 `type` 字段 + 各自 Pydantic payload schema（`app/schemas/request_payload.py`）保证。代价是 DB 层无法对 payload 内部字段加约束，用应用层校验补偿。

**D4 一次需求可拆成多个申请单（复合需求）。**
main.md 的示例句子同时包含"申请服务器"和"开通权限"。`understand` 节点输出 `requests: list[RequestDraft]`（1..n），每个 draft 独立做策略判定、独立生成审批项，执行时按 `depends_on` 顺序串行。避免"一个需求只能办一件事"的产品缺陷。

**D5 首次执行与审批恢复是两次独立执行。**
`interrupt()` 不会阻塞线程，它让本次图执行以 `__interrupt__` 结束并落盘。审批通过后由 `resume_task` 用同一 `thread_id` + `Command(resume=payload)` 重新进入图。这样 Celery 里不需要长驻协程。防重复执行靠 `executions.idempotency_key` 唯一约束 + 执行前查台账（阶段六另加 Postgres advisory lock；Redis 任务级锁在阶段七）。

**D6 LLM 可替换、可离线。**
`LLMClient` 协议两个实现：`OpenAICompatClient`（真实模型）与 `RuleBasedLLM`（正则/关键词规则，确定性）。测试与评测默认 `LLM_MODE=rule`，保证 pytest 无网络、无费用、可复现；真实模型只做 smoke 验证。规则实现同时是线上兜底：结构化输出连续失败 2 次后降级。

**D7 混合检索用 RRF 融合，不做 LLM 重排。**
`score = Σ 1/(60 + rank)`，再叠加规则加权（标题命中 +0.2、条款号精确命中 +0.3、同 category +0.1）。确定性、可单测、零成本；LLM 重排留作后续优化项。

**D8 状态机以 checkpointer 为唯一真相，业务表只存事实。**
`tasks` 表只存对外可见状态与最终结果；节点级中间态全在 checkpointer。`task_events` 记录对外可见的进度事件（节点进入/退出、工具调用、审批等待），用于轮询与排障。

## 5. 目录结构

```
OpsPilot/
├── app/
│   ├── main.py                     FastAPI 入口：lifespan、中间件、路由、异常处理
│   ├── api/
│   │   ├── deps.py                 身份解析、分页、DB/Redis 依赖
│   │   ├── router.py               汇总 v1 路由
│   │   └── v1/
│   │       ├── health.py           /healthz /readyz /meta
│   │       ├── tasks.py            提交需求、查状态、查事件、补充参数、取消
│   │       ├── requests.py         申请单查询
│   │       ├── approvals.py        待办、通过、拒绝
│   │       ├── audit.py            审计日志查询
│   │       ├── catalog.py          资源/项目/成员/权限/部署 只读查询
│   │       └── admin.py            seed / reset / 配额查看（模拟系统管理）
│   ├── core/
│   │   ├── config.py               pydantic-settings，分 local/docker/test 三套默认值
│   │   ├── logging.py              JSON 结构化日志 + request_id/task_id 上下文
│   │   ├── errors.py               AppError 体系 + 全局异常处理器
│   │   ├── security.py             Principal、项目成员校验、权限码校验
│   │   ├── redis.py                Redis 客户端、缓存装饰器、分布式锁
│   │   └── ids.py                  雪花式 request_no / 幂等键生成
│   ├── db/
│   │   ├── base.py                 DeclarativeBase、时间戳 Mixin、枚举基类
│   │   ├── session.py              async engine / sessionmaker / 事务上下文
│   │   ├── models/                 users/projects/resources/workflow/audit 五组模型
│   │   └── repositories/           每张聚合根一个仓储（task/request/approval/...）
│   ├── schemas/                    API DTO + LLM 结构化输出模型 + 申请单 payload
│   ├── services/                   业务服务（无 HTTP、无 LLM）：task/request/approval/
│   │                               execution/audit/quota/permission/deployment
│   ├── agent/
│   │   ├── state.py                OpsState TypedDict + InterruptPayload
│   │   ├── graph.py                建图、注册节点与条件边、compile(checkpointer)
│   │   ├── runner.py               run_task/resume_task 的协程入口（Celery 调用）
│   │   ├── nodes/                  12 个节点，一节点一文件
│   │   ├── prompts/                intent.py/clarify.py/answer.py
│   │   └── llm/                    client.py(协议) openai_compat.py rule_based.py
│   ├── policy/
│   │   ├── engine.py               规则编排、短路、决策聚合
│   │   ├── models.py               PolicyDecision/RuleResult/Violation/RiskLevel
│   │   └── rules/                  ownership/quota/permission/window/duplicate/risk
│   ├── rag/
│   │   ├── loaders.py              markdown → Document(id/title/category/条款号)
│   │   ├── splitter.py             按标题层级 + 条款切分，保留 metadata
│   │   ├── embedder.py             OpenAI 兼容 / 确定性 Hash（测试用）
│   │   ├── bm25_index.py           jieba + BM25Okapi，索引持久化到 data/
│   │   ├── milvus_store.py         collection 管理、upsert、search
│   │   ├── hybrid.py               BM25+向量 → RRF → 规则加权 → top_k
│   │   └── ingest.py               ingest 入口（幂等重建）
│   ├── mcp/
│   │   ├── server/
│   │   │   ├── app.py              FastMCP 实例、传输配置、启动入口
│   │   │   ├── guard.py            工具统一装饰器：入参校验/actor 校验/审计/错误包装
│   │   │   └── tools/              resource.py permission.py deployment.py audit.py
│   │   └── client/
│   │       ├── manager.py          连接生命周期、重试、超时
│   │       └── schemas.py          工具出入参 Pydantic 模型（与 server 共用）
│   ├── tasks/
│   │   ├── celery_app.py           broker/backend、序列化、路由、超时
│   │   ├── workflow_tasks.py       run_task / resume_task
│   │   └── maintenance_tasks.py    expire_approvals（beat，每 5 分钟）
│   └── observability/
│       └── langfuse.py             callback handler 工厂 + 节点 span + 降级为 Noop
├── knowledge/                      4 类规范 Markdown（≥12 篇），含条款编号
├── evals/
│   ├── scenarios/                  ≥20 个 YAML 场景（输入/期望意图/期望判定/期望工具）
│   └── run_eval.py                 指标统计：意图、槽位、检索命中、策略、端到端
├── migrations/                     Alembic（async 模板）
├── scripts/
│   ├── seed_demo.py                种子数据（用户/项目/资源/配额/部署）
│   ├── ingest_kb.py                知识库重建
│   └── demo.ps1                    端到端演示脚本（提交→审批→结果）
├── tests/
│   ├── conftest.py                 DB/Redis/MCP 内存会话 fixture
│   ├── unit/                       纯函数：策略规则、RRF、切分、幂等键
│   ├── integration/               API+DB、MCP 工具、checkpointer、Celery eager
│   └── e2e/                       三条业务全链路（LLM_MODE=rule）
├── docker/Dockerfile
├── docker-compose.yml
├── docs/                          本目录
├── pyproject.toml
└── .env.example
```

## 6. 三条核心业务流程

### 6.1 流程 A：测试环境资源申请（含复合需求）
```
POST /api/v1/tasks {user_id:12, project_id:3,
  text:"帮我给项目 A 申请一台 4 核 8G 的测试服务器，并给项目组成员开通访问权限"}

prepare   : tasks 落库(queued)，Redis 幂等键占位 → Celery run_task
understand: intent=resource_request(+permission_request)，requests=[
              {type:resource, spec:{cpu:4,memory_gb:8,count:1,env:staging}},
              {type:permission, codes:["resource.access"], scope:"project_members"}]
validate  : payload schema 校验通过，missing=[]
retrieve  : top5 条款 → 「资源申请规范 3.2 测试环境单项目上限 16 核 32G」
gather    : check_quota(3) / query_resource(...) / query_project_members(3) 并行
decide    : R1 成员 ✓ R3 配额 4+已用 6=10 ≤16 ✓ R4 有可用资源 ✓
            R5 risk=2(资源申请+批量授权) → REQUIRE_APPROVAL
request   : 创建 2 条 op_requests(pending_approval) + 2 条 approvals(expires 24h)
approve   : interrupt(approval) → 执行结束，任务置 waiting_approval
--- 审批人 POST /api/v1/approvals/7/approve ---
resume    : Command(resume={decision:"approved",comment:"同意"})
execute   : step1 create_resource_request(幂等键 k1) → 成功，写 executions+audit
            step2 grant_permission(幂等键 k2) → 成功
verify    : query_resource 回读 status=allocated；check_permission 回读=True
finalize  : tasks=succeeded，result 汇总两条申请单号与资源编码
```
关键点：审批前不产生任何副作用；`executions` 唯一约束保证重复恢复不会二次分配资源。

### 6.2 流程 B：项目权限申请
```
text:"给张三开通项目 B 的部署权限，只到月底"
understand: intent=permission_request, spec={target_user:zhangsan, codes:["deploy.trigger"], expires_at:月末}
gather    : query_project_members(B) → 张三已是 viewer；check_permission → deploy.trigger=False
decide    : R2 actor 具备 perm.grant ✓；R5 提升到 deploy.trigger → risk=2 → 需审批
request   : 1 条 op_request
approve   : interrupt
execute   : grant_permission → permissions 新增(active) 带 expires_at
verify    : check_permission → True；过期时间一致
```
关键点：`permissions` 用部分唯一索引 `where status='active'` 防止同码重复授予；到期由查询时过滤 `expires_at` 体现，不做后台清理。

### 6.3 流程 C：部署变更申请
```
text:"把项目 C 的 order-service 部署到 staging，版本 v1.4.2"
understand: intent=deploy_request, spec={service:"order-service", env:"staging", version:"v1.4.2"}
gather    : query_deployment(C, order-service, staging) → 当前 v1.4.1, status=idle
retrieve  : 「部署变更规范 2.1 变更窗口 工作日 10:00-18:00；2.4 版本必须已构建」
decide    : R7 当前时间 14:20 在窗口内 ✓；R8 24h 内无同版本重复申请 ✓
            R5 staging + 版本升级 → risk=2；若 env=prod 或无回滚基线 → risk=3
            prod 场景额外规则：必须指定 rollback_version，否则 DENY
request   : 1 条 op_request
approve   : interrupt → 审批人放行
execute   : create_change_request → trigger_deploy(幂等键) → deployments.status=deploying
verify    : 轮询 query_deployment 至 success（上限 30s，超时记 partial）
finalize  : succeeded/partial，落 audit(version/操作人/单号)
```
关键点：时间窗口判定用注入的 `Clock`（`app/core/clock.py`），测试可冻结时间，保证规则可测。

## 7. API 设计（v1）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` `/readyz` | 存活 / 依赖就绪（PG、Redis） |
| GET | `/api/v1/meta` | 版本、环境、LLM/检索模式 |
| POST | `/api/v1/tasks` | 提交需求，`client_request_id` 幂等（Redis + DB），返回 202 + task_id |
| GET | `/api/v1/tasks/{id}` | 状态、当前节点、等待的审批/澄清、结果 |
| POST | `/api/v1/tasks/{id}/clarify` | 补充缺失参数并恢复工作流 |
| GET | `/api/v1/tasks/{id}/requests` `/executions` | 任务的申请单 / 工具执行台账 |
| GET | `/api/v1/requests` `/requests/{id}` | 申请单列表/详情（仅本人参与的项目） |
| GET | `/api/v1/approvals` `/approvals/{id}` | 审批待办与详情 |
| POST | `/api/v1/approvals/{id}/approve` \| `/reject` | 审批决策（已决策返回 409，越权 403） |
| GET | `/api/v1/projects` `/projects/{id}/members` `/resources` `/permissions` `/deployments` | 只读查询（项目/成员带 Redis 缓存） |
| POST | `/api/v1/admin/seed` `/admin/reset` | 种子与重置（需 admin token，同时失效缓存） |

统一响应：成功直接返回资源体；失败 `{"code":"QUOTA_EXCEEDED","message":"...","request_id":"...","details":{...}}`。

**未实现（如实记录）**：`/tasks/{id}/events`（进度事件接口，当前用 `GET /tasks/{id}` 轮询）、
`/tasks/{id}/cancel`、`/audit-logs` 查询接口（`audit_logs` 已有写入方，查询留待扩展）。

## 8. 安全边界

### 8.1 身份（明确简化项）
`X-User-Id` 头 + `app/core/security.py` 校验用户存在且启用，产出 `Principal`。管理员接口额外要求 `X-Admin-Token`。这是**开发态方案**，README 中标注生产需替换为 JWT/OIDC。MCP Server 侧使用 `MCP_SERVICE_TOKEN` 做传输层鉴权。

### 8.2 三道防线
1. 策略引擎（应用内核，必经，LLM 不可绕过）。
2. MCP 工具级校验（actor 是否项目成员、是否持有对应权限码、资源是否属于该项目）。
3. DB 约束（幂等键唯一、审批单活跃唯一、审计 append-only）。

### 8.3 环境隔离
`APP_ENV=local|docker|test`；模拟系统数据全部带 `is_mock=true` 语义（表名/注释标明），无真实凭据，`.env` 不入库。

## 9. 实现状态（阶段八收尾，2026-12-12）

| 能力 | 实现位置 | 状态 |
|---|---|---|
| 12 节点状态机 + Postgres 检查点 + 双中断 | `app/agent/` | ✅ |
| RAG 混合检索（BM25 + Milvus + RRF） | `app/rag/` | ✅ |
| MCP Server（10 工具、双层鉴权、写工具幂等） | `app/mcp/` | ✅ |
| 确定性策略引擎（6 规则 + fail-closed） | `app/services/policy_engine.py` | ✅ |
| 人工审批 + `Command(resume)` 恢复 + 超时 | `app/api/v1/approvals.py`、`app/worker/tasks.py` | ✅ |
| Celery worker/beat、Redis 幂等键/锁/缓存 | `app/worker/`、`app/services/` | ✅ |
| Langfuse Trace（无 key 降级） | `app/observability/` | ✅ |
| 端到端评测 27 场景 | `evals/`、`scripts/run_eval.py` | ✅ |
| 完整 Compose（api/mcp/worker/beat + milvus profile） | `docker-compose.yml` | ✅ |
| 演示脚本 | `scripts/demo.ps1` | ✅ |
| 进度事件 / 取消 / 审计查询接口 | - | ❌ 未实现（见 §7） |

已知简化：`X-User-Id` 头鉴权；Milvus Lite 单进程文件锁（脚本与 API 同时跑时脚本侧 RAG 降级）；
审批为整单粒度（无部分通过/转交/加签）；评测口径为规则 LLM（真实模型仅 smoke）。

## 10. 一个月可行性评估

**结论：可以完成，但必须按下列裁剪执行，且阶段六/七是关键路径，需预留 3 天缓冲。**

| 风险项 | 原始要求的代价 | 采用方案 |
|---|---|---|
| Milvus standalone | etcd+MinIO+Milvus 三容器，约 2GB 内存 | 默认 Milvus Lite（单文件，`pymilvus` 内置），compose 提供 `--profile milvus` 完整版用于演示；Lite 下只用 FLAT 索引，不依赖分区/标量索引 |
| Langfuse 自建 | 需 PG+ClickHouse+Redis+MinIO 五容器 | 用 Langfuse Cloud 免费版（填 3 个 env）；无 key 自动降级 Noop，不阻塞主流程 |
| 8 阶段串行 | 阶段七接入 Celery 会返工阶段三~六 | 阶段三即固化 `agent/runner.run_task(task_id, resume=None)` 入口，前期由 BackgroundTasks 触发，阶段七只替换调度器 |
| Celery + async 图 | 事件循环与连接池冲突 | 每任务 `asyncio.run`；checkpointer 在任务内创建并关闭；worker `prefork -c 2`、`acks_late`、`prefetch=1` |
| 10 个 MCP 工具 | 校验/审计/幂等重复代码爆炸 | 统一 `guard.py` 装饰器（Pydantic 入参、actor 校验、审计、错误包装、幂等键） |
| 20 个评测场景 | 依赖真实 LLM 则不稳定、费钱 | 评测跑 `LLM_MODE=rule` 确定性管线；真实 LLM 仅 smoke 用例 |
| 参数补全 interrupt | 任务长期挂起，checkpoint 堆积 | 澄清最多 2 轮，超时 24h 由 beat 清理并置 failed |
| 完整 RBAC | 成本高、演示价值低 | 4 角色（owner/maintainer/developer/viewer）+ 权限码表 + 项目级校验 |
| MCP 无标准用户鉴权 | 协议层不带用户上下文 | actor 作为必填入参 + 服务端二次校验 + 传输层 token；文档写明局限 |

被裁剪的需求（如双人审批、真实 K8s、SSE 流式、前端）统一记入 PLAN.md 的「明确不做」清单，不隐性丢弃。
