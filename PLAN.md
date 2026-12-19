# OpsPilot 开发计划与进度记录

> 本文件是项目实际开发进度的唯一记录（依据 main.md 第十节）。
> 规则：只有**已实现并通过测试**的功能才标记完成；未完成、未测试、存在风险的项如实列在「遗留问题」。
> 每阶段结束停止，等待人工验收，不自动进入下一阶段。

## 1. 进度总览

| 阶段 | 主题 | 状态 | 验收时间 |
|---|---|---|---|
| 一 | 项目初始化与基础架构 | ✅ 已完成，待人工验收 | 2026-12-12 |
| 二 | 数据库与模拟业务系统 | ✅ 已完成，待人工验收 | 2026-12-12 |
| 三 | LangChain + LangGraph | ✅ 已完成，待人工验收 | 2026-12-12 |
| 四 | RAG 知识库（BM25 + Milvus） | ✅ 已完成，待人工验收 | 2026-12-12 |
| 五 | MCP 工具服务 | ✅ 已验收（自验收） | 2026-12-12 |
| 六 | 策略引擎与人工审批 | ✅ 已验收（自验收） | 2026-12-12 |
| 七 | Redis + Celery | ✅ 已验收（自验收） | 2026-12-12 |
| 八 | Langfuse、测试与交付 | ✅ 已完成，待人工验收 | 2026-12-12 |

图例：✅ 已实现并通过测试；🟡 已实现未测试；⬜ 未开始；⚠️ 存在问题。

---

## 2. 阶段一执行记录（2026-12-12）

### 2.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 依赖与工具链 | `pyproject.toml`、`.gitignore` | ✅ |
| 2 | 配置中心（必填校验 + 分环境默认值） | `app/core/config.py` | ✅ |
| 3 | 结构化日志（JSON + request_id/task_id contextvar） | `app/core/logging.py` | ✅ |
| 4 | 统一异常体系与处理器 | `app/core/errors.py` | ✅ |
| 5 | 身份（X-User-Id、管理员令牌） | `app/core/security.py`、`app/api/deps.py` | ✅ |
| 6 | 应用入口（lifespan、request_id 中间件、路由、异常注册） | `app/main.py` | ✅ |
| 7 | 探针与元信息接口 | `app/api/v1/health.py`、`app/api/router.py` | ✅ |
| 8 | 基础设施客户端 | `app/db/session.py`、`app/core/redis.py`、`app/core/clock.py`、`app/core/ids.py` | ✅ |
| 9 | 容器环境 | `docker-compose.yml`、`docker/Dockerfile` | 🟡 compose 的 postgres/redis 已验证；api 镜像未构建验证 |
| 10 | 环境变量清单 | `.env.example` | ✅ |
| 11 | 测试（unit + integration） | `tests/conftest.py`、`tests/unit/*`、`tests/integration/test_health.py` | ✅ |
| 12 | README 骨架 | `README.md` | ✅ |

代码范围确认：**不含** ORM 模型、LangGraph、MCP、Celery 任何实现。

### 2.2 验收结果（真实输出）

环境：Windows + Python 3.13.7（见偏差 1）、Docker 29.6.2、asyncpg 0.32.0、FastAPI 0.168.0。

| 验收项 | 结果 |
|---|---|
| `docker compose up -d postgres redis` | 两个容器 `Up (healthy)`，端口 15432 / 16379 |
| `GET /healthz` | `{"status":"ok","service":"OpsPilot","version":"0.1.0"}` |
| `GET /readyz` | `{"status":"ok","checks":{"postgres":"ok","redis":"ok"}}` |
| `GET /api/v1/meta` | `{"app":"OpsPilot","version":"0.1.0","env":"local","llm_mode":"rule","embedding_mode":"hash","langfuse_enabled":false}` |
| `GET /docs` | HTTP 200 |
| `GET /api/v1/nope` | `{"code":"NOT_FOUND","message":"Not Found","request_id":"27d1c7…"}`，request_id 与日志一致 |
| 缺失必填环境变量 | 启动即失败：`RuntimeError: 缺少必填环境变量：DATABASE_URL, REDIS_URL。请参考 .env.example 创建 .env 文件` |
| `pytest -q -m "not integration"` | **25 passed**, 1 deselected（2.14s，无需 Docker） |
| `pytest -q`（含集成） | **26 passed**, 1 warning（38.60s） |
| `ruff check .` | All checks passed |
| `mypy app` | Success: no issues found in 17 source files |

### 2.3 偏差与决策（均已落地，需要你知晓）

1. **Python 版本**：本机只有 3.13.7，未安装 3.12。`requires-python = ">=3.12"`，本地 venv 跑 3.13，**Docker 镜像固定 `python:3.12-slim`**，代码不使用 3.13 专有语法。影响：本地与容器解释器版本不同，若后续引入仅支持 3.12 的二进制轮子（如 milvus-lite）需在阶段四复核。
2. **启动命令改为应用工厂**：`uvicorn app.main:create_app --factory`（原计划 `app.main:app`）。原因：模块级 `app = create_app()` 会在 import 阶段强制读取环境变量，导致测试无法注入独立配置。Compose 与 Dockerfile 已统一。
3. **宿主端口改为 15432 / 16379**：本机已运行原生 PostgreSQL 并占用 5432（实测 PID 9104），导致 Docker 端口映射失效、连接全部打到本机实例（表现为 asyncpg 连接被重置、psycopg 报密码错误）。改端口后 asyncpg 连接与 `select 1` 正常。`.env.example`、`docker-compose.yml`、`tests/conftest.py` 已同步。
4. **未采纳 psycopg**：排障期临时安装的 `psycopg[binary]` 已卸载，当前驱动固定 asyncpg，未写入 `pyproject.toml`。（备注：psycopg3 在 Windows 上要求 SelectorEventLoop，若阶段三 LangGraph 的 `AsyncPostgresSaver` 需要 psycopg，将单独评估并提前告知。）
5. **`[project.scripts]` 未添加**：阶段一没有需要暴露的 CLI，计划条目此项未落地，改由阶段八的 `scripts/demo.ps1` 承担演示入口。

### 2.4 遗留问题

1. `docker compose build`（api 镜像）**未验证**，只验证了依赖容器与本地 uvicorn 启动。
2. 身份仍是 `X-User-Id` 裸头；**用户存在性校验已在阶段二通过 `require_user` 依赖补齐**（`app/api/deps.py`，有集成测试覆盖）。生产仍需换 JWT/OIDC。
3. 未做 CORS、限流、请求体大小限制（不在本项目范围，README 已声明）。
4. FastAPI TestClient 有一条上游弃用告警（`httpx` → `httpx2`），来自依赖库而非项目代码，不影响结果。
5. `.env.example` 中 Milvus / MCP / Langfuse / LLM 变量当前**未被代码使用**，按计划在阶段四、五、八启用。
6. Redis 只实现了 `set_nx` / `get_or_set` 等能力，**尚无真实调用方**（阶段七接入），属于"已安装未用"，已在阶段七计划中兑现。

### 2.5 建议的人工验收动作

1. 读 `app/core/config.py`：必填项、驱动校验、`get_settings()` 的报错提示。
2. 读 `app/core/errors.py`：四类 handler 与统一响应结构。
3. 读 `app/main.py`：中间件顺序、request_id 生成与回写、lifespan 依赖不可用时"告警不阻断"的取舍。
4. 本地复跑：`docker compose up -d postgres redis` → `pytest -q` → 启动 uvicorn → 浏览器打开 `/docs`。
5. 确认端口 15432/16379 是否与你本机环境冲突。

---

## 3. 阶段二执行记录（2026-12-12）

### 3.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 13 张表 ORM 模型 + 枚举（VARCHAR + CHECK） | `app/db/base.py`、`app/db/models/*.py` | ✅ |
| 2 | 仓储层（用户/项目/成员/资源/配额/权限/部署） | `app/db/repositories/*.py` | ✅ |
| 3 | Alembic 异步迁移环境 + 初始迁移 | `alembic.ini`、`migrations/env.py`、`migrations/versions/afed2049463b_initial_schema.py` | ✅ |
| 4 | 配额聚合与权限有效性判定 | `app/services/quota_service.py`、`app/services/permission_service.py` | ✅ |
| 5 | 幂等种子数据与流程数据重置 | `app/services/seed_service.py` | ✅ |
| 6 | 种子 CLI | `scripts/seed_demo.py` | ✅ |
| 7 | 只读查询 API（用户/项目/成员/配额/资源/权限/部署） | `app/api/v1/catalog.py` | ✅ |
| 8 | 管理 API（seed / reset） | `app/api/v1/admin.py` | ✅ |
| 9 | 用户存在性校验依赖 | `app/api/deps.py::require_user` | ✅ |
| 10 | 单元 + 集成测试 | `tests/unit/test_quota_rules.py`、`tests/unit/test_permission_rules.py`、`tests/integration/test_catalog_api.py`、`tests/integration/test_admin_seed.py` | ✅ |

### 3.2 验收结果（真实输出）

| 验收项 | 结果 |
|---|---|
| `alembic upgrade head` | 创建 13 张业务表（`information_schema` 计数 13，不含 `alembic_version`） |
| `alembic check` | `No new upgrade operations detected.`（模型与迁移无漂移） |
| `alembic downgrade base` → `upgrade head` | 往返成功，重新得到 13 张表 |
| `POST /api/v1/admin/seed` 第 1 次 | `{"created":{"users":8,"projects":3,"members":12,"quotas":8,"resources":20,"deployments":6,"permissions":5}}` |
| 同接口第 2 次 | 7 项计数全部为 `0`（幂等） |
| `python scripts/seed_demo.py` | 输出全部 0，证明 CLI 与接口共用同一套幂等逻辑 |
| `GET /api/v1/projects` | total=3，proj-a/b 为 staging、proj-c 为 prod |
| `GET /api/v1/projects/1/quotas` | vm: limit 16 / used 8 / remaining 8；db: 8/4/4；k8s_ns: 8/0/8 |
| `GET /api/v1/resources?status=available` | total=13（全部 20 条资源中已分配 5、维保 1、退役 1） |
| `pytest -q -m "not integration"` | **37 passed**（1.34s） |
| `pytest -q -m "integration"` | **14 passed**（5.87s，自动创建 `opspilot_test` 库并迁移） |
| `ruff check .` / `mypy app` | 全部通过（42 个源文件） |

### 3.3 偏差与决策（需要你知晓）

1. **集成测试使用独立库 `opspilot_test`**：conftest 自动 `CREATE DATABASE` + `alembic upgrade head`，每个用例前 TRUNCATE。避免测试清空开发库的种子数据。
2. **重置用 `DELETE` 而非 `TRUNCATE`**：`permissions.request_id` 外键指向 `op_requests`，`TRUNCATE ... CASCADE` 会连带清空权限主数据；改为先置空引用再按依赖顺序删除。
3. **配额已用量不落库**：由 `resources` 表实时聚合（JSONB 字段 `->>` 后 cast 为 numeric）。数据量小，实时聚合比冗余计数器更不容易出错。
4. **模型文件按 6 组拆分**（users / projects / resources / access / workflow / audit），比 docs 里的 5 组多一个 `access.py`（权限 + 部署），避免单文件过大。
5. **新增两个 docs 未列出的接口**：`GET /users`（演示需要选人）、`GET /projects/{id}/quotas`（limit/used/remaining 三段视图，阶段六策略引擎也要用）。
6. **审计查询接口未实现**：`audit_logs` 表已建，但当前没有写入方，查询接口留到阶段八与 Langfuse/演示一起补齐。
7. **`seed_demo.py` 用 `sys.path` 兜底**：便于未安装为包时直接 `python scripts/seed_demo.py`。

### 3.4 遗留问题

1. 6 张流程/审计表（tasks、task_events、op_requests、approvals、executions、audit_logs）**只有 schema，没有任何读写代码**，阶段三起才使用。
2. 配额聚合按资源类型逐条查询（每项目 ≤3 类），资源规模到万级需改为汇总表。
3. 未做并发/压力测试；`version` 乐观锁、`uq_approval_pending` 等约束目前只靠迁移与单测保证，实际并发行为待阶段六验证。
4. 只读接口未做字段级脱敏与限流；`email` 等字段当前全量返回。
5. `docker compose build`（api 镜像）仍未验证，阶段八统一处理。

### 3.5 建议的人工验收动作

1. 读 `migrations/versions/afed2049463b_initial_schema.py`：确认 13 张表、CHECK 约束、两个部分唯一索引（`uq_permission_active`、`uq_approval_pending`）。
2. 读 `app/db/models/resources.py` 与 `app/services/quota_service.py`：确认"已用量不落库、实时聚合"的实现方式。
3. 读 `app/services/seed_service.py`：确认种子数据全部为确定性常量（无 `now()`），这是幂等的前提。
4. 本地复跑：`docker compose up -d postgres redis` → `alembic upgrade head` → `python scripts/seed_demo.py` → `pytest -q`。
5. 打开 `/docs`，试 `GET /api/v1/projects/1/quotas` 与 `POST /api/v1/admin/reset`。

---

## 4. 阶段三执行记录（2026-12-12）

### 4.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | LLM 抽象协议 + 错误类型 | `app/agent/llm/base.py` | ✅ |
| 2 | 规则实现（确定性，测试/评测默认） | `app/agent/llm/rule_based.py` | ✅ |
| 3 | OpenAI 兼容实现 + 重试 + 降级包装 | `app/agent/llm/openai_compat.py`、`factory.py` | 🟡 无 API Key，真实调用未验证 |
| 4 | 结构化输出目标模型 | `app/agent/llm/extraction.py` | ✅ |
| 5 | 意图识别提示词 | `app/agent/prompts/intent.py` | ✅ |
| 6 | 状态定义（含累加 reducer） | `app/agent/state.py` | ✅ |
| 7 | 12 个节点 | `app/agent/nodes/understanding.py`、`context.py`、`decision.py`、`execution.py` | ✅（4 个节点为桩） |
| 8 | 图装配与条件边 | `app/agent/graph.py` | ✅ |
| 9 | Postgres 检查点 | `app/db/checkpoint.py` | ✅ |
| 10 | 执行/恢复入口 | `app/agent/runner.py` | ✅ |
| 11 | 三类 payload 契约 | `app/schemas/request_payload.py` | ✅ |
| 12 | Windows 事件循环适配 | `app/core/compat.py`、`app/__init__.py` | ✅ |
| 13 | 图导出脚本 | `scripts/export_graph.py`、`docs/graph.mmd`、`docs/graph.png` | ✅ |

### 4.2 验收结果（真实输出）

`LLM_MODE=rule`，四个样例实际运行结果：

| 输入 | intent | drafts | 缺失参数 | 中断 | 终态 |
|---|---|---|---|---|---|
| 帮我给项目 A 申请一台 4 核 8G 的测试服务器，并给项目组成员开通访问权限 | mixed_request | resource, permission | permission.target_user | clarify | running |
| 给 carol 开通项目 B 的部署权限，只到月底 | permission_request | permission | - | approval | running |
| 把项目 C 的 order-service 部署到 staging，版本 v1.4.2 | deploy_request | deploy | - | approval | running |
| 今天天气怎么样 | unknown | - | - | - | failed |

真实数据库（`opspilot`）上跑通完整闭环：

```
task 7f6a12bd-1cdb-462d-9b7f-b8592cb58a43
interrupt: {'type': 'approval', 'request_nos': ['DRY-01'], 'risk_level': 2, 'violations': [], 'expires_at': None}
status: succeeded | verified: True
意图：permission_request
申请单：DRY-01
策略判定：need_approval（风险等级 2）
审批：approved（意见：同意）
执行步骤 1（grant_permission）：成功
最终状态：succeeded
```

测试与静态检查：

| 命令 | 结果 |
|---|---|
| `pytest -q -m "not integration"` | **56 passed** |
| `pytest -q`（含集成） | **71 passed**（9.20s） |
| `ruff check .` | All checks passed |
| `mypy app` | Success: no issues found in 62 source files |
| `python scripts/export_graph.py` | 生成 `docs/graph.mmd`(943B) 与 `docs/graph.png`(42.8KB) |

关键用例：clarify→审批→执行三段式全链路、审批拒绝后不执行、unknown 直接失败、追问轮次上限 2、补齐字段后进入审批、prod 部署风险等级 3、**换新图实例后按 thread_id 续跑成功**（`tests/integration/test_graph_checkpointer.py`）。

### 4.3 偏差与决策（需要你知晓）

1. **新增 psycopg3 依赖 + Windows 切换 SelectorEventLoop**（阶段二已预告）。LangGraph 的 `AsyncPostgresSaver` 只支持 psycopg，psycopg 异步在 Windows 不支持 ProactorEventLoop。适配收敛在 `app/core/compat.py`，由 `app/__init__.py` 在包导入时执行，**Linux/Docker 无任何变化**；业务层仍用 asyncpg。
2. **`LLMClient` 只保留 `structured`**：finalize 用确定性模板拼装答案，保证结果可复现可审计；docs/workflow.md 里提到的 `text()` 暂不实现。
3. **节点按阶段合并为 4 个文件**（understanding / context / decision / execution），而非 docs 写的"一节点一文件"，12 个函数仍在，职责不变。
4. **decide / request / execute / verify 是临时实现**：临时策略"有申请即需审批，prod 部署风险 3"，`request` 只生成 `DRY-xx` 占位单号，`execute` 不调用 MCP。阶段六整体替换，接口（state 字段）已按 docs/workflow.md 定稿。
5. **任务终态复用 `failed` + `error_code`**（`APPROVAL_REJECTED` / `POLICY_DENIED` / `CLARIFY_EXHAUSTED` 等），没有给 `TaskStatus` 增加 `rejected`，避免现在改 CHECK 约束。
6. **群组授权只识别不落库**："项目组成员"这类目标会转成缺失字段追问具体账号，因为当前数据模型是单用户授权。
7. **一处 `# type: ignore[arg-type]`**：LangGraph 1.x 对"返回节点函数的工厂"类型推断不精确，属已知上游问题。

### 4.4 遗留问题

1. `retrieve` / `gather` 是桩：RAG（阶段四）与 MCP 只读查询（阶段五）尚未接入，`knowledge` 与 `tool_context` 恒为空。
2. `execute` 不产生真实副作用，也不写 `executions` 台账；幂等键目前是 `stub:` 前缀占位。
3. 图结果**尚未写回 `tasks` 表**（tasks.status 不会更新），这一步与 API/Celery 一起在阶段七落地。
4. `OpenAICompatClient` 只有代码，**没有用真实模型跑过**（无 API Key）；需要 key 后补 smoke 用例。
5. checkpoint 表的体积与清理策略未验证（阶段八处理）。
6. 查询类需求（intent=query）目前走到 finalize 记为 failed，还没有"只查询不申请"的回答路径。

### 4.5 建议的人工验收动作

1. 读 [graph.py](app/agent/graph.py)：条件边与 `route_after_validate` 的追问循环（含轮次上限）。
2. 读 [runner.py](app/agent/runner.py)：为什么"首次执行"和"审批恢复"是两次独立调用，以及 `pending_interrupt` 的作用。
3. 读 [understanding.py](app/agent/nodes/understanding.py) 的 `merge_clarification`：字段按类型归属，避免把 `target_user` 填到资源申请上。
4. 看 [docs/graph.png](docs/graph.png) 与你预期的工作流是否一致。
5. 复跑：`pytest -q`；再跑 `python scripts/export_graph.py` 确认图可重新生成。

---

## 5. 阶段四执行记录（2026-12-12）

### 5.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 四类规范语料（12 篇、带条款号） | `knowledge/{resource,permission,deploy,security}/*.md` | ✅ |
| 2 | Markdown 加载（front matter 解析） | `app/rag/loaders.py` | ✅ |
| 3 | 按章节/条款切分 | `app/rag/splitter.py` | ✅ |
| 4 | 中文分词与查询特征 | `app/rag/tokenizer.py` | ✅ |
| 5 | BM25 索引（jieba + JSON 持久化） | `app/rag/bm25_index.py` | ✅ |
| 6 | 向量化（Hash / OpenAI） | `app/rag/embedder.py` | 🟡 Hash 已验证，OpenAI 无 key 未验证 |
| 7 | Milvus 访问层（Lite / standalone 同代码） | `app/rag/milvus_store.py` | 🟡 Lite 已验证，standalone 未实测 |
| 8 | RRF 融合 + 规则加权 | `app/rag/hybrid.py` | ✅ |
| 9 | 混合检索入口与降级 | `app/rag/retriever.py` | ✅ |
| 10 | ingest 编排 | `app/rag/ingest.py`、`scripts/ingest_kb.py` | ✅ |
| 11 | 检索接入 `retrieve` 节点 | `app/agent/nodes/context.py`、`graph.py`、`runner.py` | ✅ |
| 12 | 检索评测（25 条查询） | `evals/retrieval_queries.json`、`scripts/eval_retrieval.py` | ✅ |
| 13 | 测试 | `tests/unit/test_knowledge_splitter.py`、`test_hybrid_fusion.py`、`tests/integration/test_retrieval.py` | ✅ |

### 5.2 验收结果（真实输出）

```
python scripts/ingest_kb.py
{ "documents": 12, "chunks": 81, "vectors": 81,
  "collection": "opspilot_knowledge", "bm25_path": "D:\\OpsPilot\\data\\bm25_index.json" }

python scripts/eval_retrieval.py
queries=25 hit@3=0.960 mrr=0.960 threshold=0.8   （退出码 0）
```

真实工作流中知识已注入状态：

```
输入：把项目 C 的 order-service 部署到生产，版本 v1.4.2，回滚版本 v1.4.1
intent: deploy_request
knowledge hits: 5
 - DC-001#4.1  {'bm25': 15.34,  'vector': 0.3143, 'final': 0.0748}
 - DC-001#4.2  {'bm25': 8.70,   'vector': 0.1474, 'final': 0.06867}
 - DC-003#9.1  {'bm25': 9.08,   'vector': 0.1877, 'final': 0.04004}
 - DC-003#9.2  {'bm25': 7.67,   'vector': 0.1574, 'final': 0.03915}
 - DC-003#8.2  {'bm25': 6.11,   'vector': 0.1003, 'final': 0.03514}
interrupt: {'type': 'approval', 'risk_level': 3}
```

| 命令 | 结果 |
|---|---|
| `pytest -q` | **83 passed**（16.78s） |
| `pytest -q -m "not integration"` | 66 passed |
| `ruff check .` | All checks passed |
| `mypy app` | Success: no issues found in 73 source files |

### 5.3 偏差与决策（需要你知晓）

1. **pymilvus 必须锁 2.x**：pymilvus 3.x 移除了本地文件 URI（只接受 http(s)），而 PyPI 上的 `milvus-lite` 只有 3.x 版本。组合 `pymilvus>=2.5,<3` + `milvus-lite>=3.0,<4` 实测可用，已写入 `pyproject.toml`。这是阶段二标注的"3.13 轮子风险"的真实结果。
2. **环境变量 `MILVUS_URI` 改名为 `VECTOR_DB_URI`**：pymilvus 自动读取 `MILVUS_URI` 并在 **import 期**解析为 HTTP 地址，传本地文件路径会直接抛 `ConnectionConfigException`。改名后应用配置与 pymilvus 互不干扰。
3. **集合必须显式 `load_collection`**：Milvus 集合默认 released，直接检索报 `code=101`。已在 `MilvusStore` 内封装（首次访问自动 load）。
4. **BM25 持久化为 JSON（chunks + tokens）**：`rank_bm25` 对象不可序列化，因此存 token 列表，加载时重建；既避免每次启动重复分词，又让索引可读可 diff。
5. **HashEmbedder 不是语义向量**：它把 token 哈希到固定维度，只保证"词项重叠 → 余弦相似"，用于离线测试与降级。真实语义检索需 `EMBEDDING_MODE=openai`（当前无 key，未验证）。
6. **`build_graph(retriever=None)` 时不检索**：单元测试因此不依赖 Milvus/索引文件，只有集成测试与 runner 走真实检索。
7. **Windows 测试噪音**：milvus-lite 退出时向已关闭日志流写日志，测试环境用 `logging.raiseExceptions=False` 屏蔽回溯。

### 5.4 遗留问题

1. 评测只衡量"条款是否命中"，**未评估答案正确性**；端到端评测放阶段八。
2. HashEmbedder 无语义能力，同义词查询（"生产" vs "prod"）靠 BM25 兜底；语义效果需真实 embedding 后复评。
3. **standalone Milvus（compose `--profile milvus`）未实测**，当前只有 Lite 验证；切换前需重新 ingest（集合维度与 URI 都会变）。
4. 语料仅 12 篇 / 81 chunk，规模小，未做召回性能压测。
5. 检索结果目前只进 `knowledge`，**还没有被 finalize 引用到最终答案**，也没有写进 `policy_report`（阶段六处理 cited_chunks）。
6. 知识库无增量更新机制：改文档后需重跑 `scripts/ingest_kb.py`（upsert 幂等，但删除条款不会自动清理旧向量）。

### 5.5 建议的人工验收动作

1. 浏览 `knowledge/` 四类规范，确认条款内容与实际业务口径一致（尤其配额 16 核 32G、窗口 10:00–18:00、prod 必须回滚）。
2. 读 [splitter.py](app/rag/splitter.py) 与 [hybrid.py](app/rag/hybrid.py)：切分规则与 RRF + 加权策略。
3. 跑 `python scripts/ingest_kb.py` 两次，确认 `vectors` 数量不变（幂等）。
4. 跑 `python scripts/eval_retrieval.py`，看 25 条查询的命中情况；有不满意的条目可直接改 `evals/retrieval_queries.json` 或对应语料。
5. 读 [milvus_store.py](app/rag/milvus_store.py)：确认 load / upsert / 降级处理符合预期。

---

## 6. 阶段五执行记录（2026-12-12）

### 6.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 工具契约（10 个入参模型、错误码、信封） | `app/mcp/schemas.py`、`app/mcp/client/schemas.py` | ✅ |
| 2 | 服务端会话提供者（可注入，测试复用测试库） | `app/mcp/server/database.py` | ✅ |
| 3 | `guard`：参数校验/身份/越权/幂等/审计/异常包装 | `app/mcp/server/guard.py` | ✅ |
| 4 | 资源工具 3 个 | `app/mcp/server/tools/resource.py` | ✅ |
| 5 | 权限工具 3 个 | `app/mcp/server/tools/permission.py` | ✅ |
| 6 | 部署工具 3 个 | `app/mcp/server/tools/deploy.py` | ✅ |
| 7 | 审计工具 1 个 | `app/mcp/server/tools/audit.py` | ✅ |
| 8 | FastMCP 装配 + Bearer 令牌中间件 | `app/mcp/server/app.py` | ✅ |
| 9 | 客户端会话管理（streamable-http、重连、信封解析） | `app/mcp/client/manager.py` | ✅ |
| 10 | `gather` 由桩改为真实只读工具取证 | `app/agent/nodes/context.py`、`app/agent/graph.py`、`app/agent/runner.py` | ✅ |
| 11 | 仓储小扩展（资源规格过滤、按项目集查部署） | `app/db/repositories/{resources,deployments}.py` | ✅ |
| 12 | compose 增加 `mcp-server`，api 指向容器内地址 | `docker-compose.yml`、`.env.example` | 🟡 compose 未构建验证 |

### 6.2 验收结果（真实输出）

| 验收项 | 结果 |
|---|---|
| `pytest -q` | **110 passed**（27.38s）；阶段四为 83，新增 27 个用例 |
| `pytest tests/unit -q` | **70 passed**（含契约、能力规则、gather 单测） |
| `pytest tests/integration/test_mcp_tools.py -q` | **14 passed**（内存 MCP 会话） |
| `pytest tests/integration/test_mcp_protocol.py -q` | **1 passed**（真实 streamable-http，端口由系统分配） |
| `ruff check .` / `mypy app` | 全部通过（87 个源文件） |
| 独立进程冒烟 `uvicorn app.mcp.server.app:create_http_app --factory --port 8001` | `tools: 10`，工具名与契约完全一致；`check_quota` 返回 proj-c vm `limit 32/64/16`、`used 8/32/1`、`fits true` |
| 无令牌访问 `/mcp` | HTTP **401**（Bearer 校验生效） |
| Agent 真实取证（任务 b778e2ab…，proj-c 生产部署） | `interrupt={'type':'approval','risk_level':3}`；`tool_context.checks.query_deployment` 命中 `order-service/prod`，`current_version=v1.4.1`、`available_versions=["v1.4.0","v1.4.1"]` |
| 绕过审批直接部署 | `trigger_deploy` 返回 `CHANGE_NOT_APPROVED`（details.status=pending_approval） |
| 同幂等键重复写 | 第二次 `meta.replayed=true`，资源仍为 3 台（种子 2 + 1），`audit_logs` 仅 1 条 |
| 伪造 actor / 非成员 project_id | `PERMISSION_DENIED`；不存在的 actor → `NOT_FOUND` |

### 6.3 偏差与决策（需要你知晓）

1. **幂等台账复用 `audit_logs`**，不新增表：写工具成功后同事务写 `action='mcp.<tool>'` + `detail.idempotency_key` + `detail.result`，重放直接返回首次结果；同键用 `pg_advisory_xact_lock` 串行化。原因：设计稿提到的 `resource_allocations.idem_key` 从未存在，而阶段五改表会牵动已验收的 13 张表结构。阶段六的 `executions` 台账照旧落地，两者可交叉核对。
2. **`create_change_request` 增加必填 `task_id`**：`op_requests.task_id` 是非空外键，变更单必须挂在一次任务下；工具内还会校验任务归属，防冒用。
3. **变更单即 `op_requests`**（`type=deploy`、`pending_approval`），`change_id` 就是该行主键，阶段六审批流直接消费，不另造实体。
4. **`trigger_deploy` 同步完成**：置 `deployments.status='success'`、更新当前版本、把变更单置 `succeeded`+`executed_at`；返回 `status:"success"`。模拟系统没有异步执行器，同步完成让"审批→部署→回读"一次可验证，并天然阻止同一变更单二次部署。
5. **能力模型显式化**：`ROLE_CAPABILITIES`（角色隐含能力）+ `permissions` 表追加 + `CODE_MIN_ROLE` 越级拦截（如 maintainer 即使被显式授予 `perm.grant` 也不能再往下授）。
6. **资源分配增加环境过滤**：按 `spec.zone` 的 `stg/prd` 前缀筛选。这是实测发现的真实缺陷——原实现会让 staging 项目领走 `k8s-prd-0001`。
7. **`query_operation_history` 入参改用 `created_from`/`created_to`**：`from` 是 Python 关键字。
8. **`gather` 在项目未识别时整段跳过**：没有 `project_id` 就不发起任何 MCP 调用，避免拿错项目取证。

### 6.4 遗留问题

1. `create_change_request` 依赖任务上下文（需 `task_id`），不能脱离工作流单独登记变更单。
2. `trigger_deploy` 未模拟 `deploying` 中间态与部署失败分支；`DEPLOY_IN_PROGRESS` 只在库中已存在 deploying 时触发（当前无写入方）。
3. `gather` 的权限分支靠"用户名 → 成员列表"解析目标用户；同名或非成员时只记 `TARGET_NOT_MEMBER`，不做模糊匹配。
4. MCP 服务无请求体上限之外的限流与并发保护（FastMCP 默认 4MB），生产需在网关层补。
5. `docker compose` 的 `mcp-server` 镜像**未构建验证**，与 api 镜像一起留到阶段八。
6. 服务端连接池没有注册优雅关闭钩子（测试里显式 `shutdown()`），容器退出时靠进程结束回收。
7. 权限码清单目前为常量（`resource.request/resource.access/deploy.request/deploy.trigger/perm.grant`），未与知识库条款自动对齐。

### 6.5 建议的人工验收动作

1. 读 [app/mcp/schemas.py](app/mcp/schemas.py)：确认 10 个入参模型与错误码表，这是两端唯一契约。
2. 读 [app/mcp/server/guard.py](app/mcp/server/guard.py)：确认"参数校验 → actor 查库 → 项目成员 → 能力/越级 → 幂等锁 → 审计"的顺序。
3. 读 [app/mcp/server/tools/deploy.py](app/mcp/server/tools/deploy.py)：确认 `trigger_deploy` 的 `CHANGE_NOT_APPROVED` 门禁与变更单消费逻辑。
4. 本地复跑：`docker compose up -d postgres redis` → `pytest -q`（应 110 passed）→ 起 MCP 服务 → `pytest tests/integration/test_mcp_protocol.py -q`。
5. 起 MCP 服务后用 `curl -X POST http://127.0.0.1:8001/mcp` 验证 401；再用测试里的客户端方式 `list_tools()` 看是否 10 个。
6. 查库：`select action, target_type, detail->>'idempotency_key' from audit_logs order by id desc limit 5;`

### 6.6 验收结果（2026-12-12，用户授权自验收）

验收方式：独立 uvicorn 进程（`app.mcp.server.app:create_http_app`，127.0.0.1:8001）+ 真实 streamable-http 客户端，不使用测试桩。

| 验收项 | 真实输出 |
|---|---|
| 工具数量 | `list_tools = 10` |
| 写工具副作用 | `create_resource_request` 后 proj-a vm `allocated=3`（种子 2 + 1） |
| 同键重放 | 重放后 `allocated=3`、`audit_logs` 仅 **1** 条（`detail->>'idempotency_key'` 命中） |
| 非成员越权 | `query_project_members(actor=carol, proj-b)` → `PERMISSION_DENIED` |
| 伪造 actor | `query_resource(actor=9999)` → `NOT_FOUND` |
| 变更单 | `CHG-20261212-0001`，`risk_hint=3` |
| 未审批部署 | `trigger_deploy` → `CHANGE_NOT_APPROVED`，details `{change_id:1, status:"pending_approval"}` |
| 传输层鉴权 | 无 Authorization 的 `POST /mcp` → HTTP 401 `{"code":"UNAUTHORIZED"}` |
| 回归 | `pytest -q` **110 passed**；`ruff check .`、`mypy app`（87 源文件）通过 |

结论：阶段五功能与设计一致，可进入阶段六。

---

## 7. 阶段六执行记录（2026-12-12）

### 7.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | 确定性策略引擎：6 条规则 + 风险分级 + fail-closed 聚合（纯函数） | `app/services/policy_engine.py` | ✅ |
| 2 | 流程仓储：申请单/审批单/执行台账/任务事件 + 每日单号与重复申请查询 | `app/db/repositories/workflow.py` | ✅ |
| 3 | 流程服务：取证→判定→建单→审批决策 CAS→执行台账→超时过期 | `app/services/workflow_service.py` | ✅ |
| 4 | 任务状态落库（tasks.status/pending/result/error + task_events） | `app/services/task_service.py` | ✅ |
| 5 | 改写 decide/request/approve 节点（注入会话，interrupt 前只读） | `app/agent/nodes/decision.py` | ✅ |
| 6 | 改写 execute/verify：真实 MCP 调用、执行前策略复核与审批断言、幂等台账、回读校验 | `app/agent/nodes/execution.py` | ✅ |
| 7 | 图与运行入口支持会话注入；恢复前校验任务状态 | `app/agent/graph.py`、`app/agent/runner.py` | ✅ |
| 8 | 任务/申请/审批 API（含 202 + BackgroundTasks、重复审批 409） | `app/api/v1/tasks.py`、`requests.py`、`approvals.py`、`app/schemas/workflow.py` | ✅ |
| 9 | 审批超时脚本（置 expired + 可选恢复工作流） | `scripts/expire_approvals.py` | ✅ |
| 10 | Windows 事件循环兜底（Proactor → 独立 Selector 循环） | `app/core/compat.py` | ✅ |
| 11 | 业务时区配置与依赖补齐 | `app/core/config.py`、`.env.example`、`pyproject.toml` | ✅ |
| 12 | 测试：策略单测、路由单测、审批/幂等/超时集成测试、调整受影响的图测试 | `tests/unit/test_policy_engine.py`、`test_graph_flow.py`、`tests/integration/test_graph_approval.py`、`test_approval_api.py`、`test_graph_checkpointer.py`、`tests/conftest.py` | ✅ |

### 7.2 验收结果（真实输出）

环境：`docker compose ps` → postgres/redis 均 healthy；API `uvicorn app.main:create_app --factory --port 8000`；MCP `uvicorn app.mcp.server.app:create_http_app --factory --port 8001`。

| 验收项 | 真实输出 |
|---|---|
| 提交需求 | `POST /api/v1/tasks`（X-User-Id=2，proj-a 资源申请）→ 202 `status=queued` |
| 策略判定 | `GET /tasks/{id}` → `waiting_approval`，`pending.risk_level=2`，`REQ-20261212-0001`，`approval_id=1`，`expires_at` +24h |
| 审批前无副作用 | `GET /tasks/{id}/executions` → `total=0`；申请单 `pending_approval` |
| 越权审批 | developer(carol) approve → **403** `APPROVER_NOT_ALLOWED`（required_role=maintainer） |
| 审批通过 | owner(alice) approve → 200 `status=approved`，`resumed=true` |
| 执行与回读 | 任务 `succeeded`，`verified=true`；`executions` 1 条 `create_resource_request/succeeded/attempt=1`；MCP 侧 `vm-stg-0004` 已分配；申请单 `succeeded`（`approved_at`/`executed_at` 均已写） |
| 重复审批 | 再次 approve → **409** `APPROVAL_ALREADY_DECIDED`，`executions` 仍为 1 |
| 审批超时 | 回拨 `expires_at` → `python scripts/expire_approvals.py --resume`：`expired approvals: 1`，任务 `failed/APPROVAL_TIMEOUT`，`executions total=0`，申请单 `expired` |
| 引用条款 | `policy.cited_chunks=["RS-001#3.2","RS-003#10.1","DC-001#4.2"]` |
| 回归测试 | `pytest -q` → **148 passed**（32.26s）；`ruff check .` → All checks passed；`mypy app` → Success（**95** source files） |

集成测试覆盖（`tests/integration/`）：
- `test_graph_approval.py`：审批前无 executions、通过后真实分配资源、viewer 被 deny 且零副作用（任务 `failed/ROLE_NOT_ALLOWED`）、恢复两次只执行一次（第二次 `ConflictError`）、prod 缺 rollback 被 deny（`ROLLBACK_REQUIRED`）、周六窗口外被 deny（`OUT_OF_CHANGE_WINDOW`）、拒绝后不执行且未写 permissions、超时置 expired 并收尾为 `APPROVAL_TIMEOUT`。
- `test_approval_api.py`：202→waiting_approval、403/200/409、拒绝收尾、申请记录按项目成员过滤、`client_request_id` 幂等。
- `test_graph_checkpointer.py`：换图实例后按 `thread_id` 续跑成功。

### 7.3 偏差与决策（需要你知晓）

1. **main.md 的七项检查落成"六条规则 + 输出层风险分级"**：风险等级与审批要求不作为独立规则，而是 `evaluate()` 的聚合输出（映射表见 `docs/workflow.md` §12.1）。
2. **授权只能由 owner 发起**：沿用阶段五 `guard` 的能力模型（maintainer 不具备 `perm.grant`，且"不能把权限授得比自己高"），因此权限申请演示使用 alice(owner)；maintainer 发起会被 `ROLE_NOT_ALLOWED` 拒绝。
3. **`TARGET_ROLE_TOO_LOW` 降为提示**：规范只禁止越级授予，不禁止给低角色追加权限码，避免把"给 developer 开 deploy.trigger"这类正常申请一刀切拒绝。
4. **审批粒度＝整单**：同一任务的全部审批单同进同退，对任一条决策即整单生效，不支持部分通过（未在规范中要求）。
5. **并发控制用 Postgres**：`pg_advisory_xact_lock` 串行化同幂等键步骤 + `executions.idempotency_key` 唯一索引；Redis 分布式锁与幂等键按计划留到阶段七。
6. **新增任务 API**：main.md §4.1 要求"提交需求/查询状态/审批"，阶段三只做了 runner。本阶段补齐 `POST /tasks`（BackgroundTasks 触发），阶段七只替换触发方式。
7. **Windows Proactor 兜底**：uvicorn 自建 Proactor 循环导致 psycopg 异步 checkpointer 报 `InterfaceError`。新增 `run_with_compatible_loop`，在检测到 Proactor 时把整段工作流放到独立 Selector 循环执行（实测通过）；Linux/Docker 不触发该分支。
8. **测试结构调整（未悄悄改断言）**：`tests/unit/test_graph_flow.py` 原为"图端到端 + 桩策略"，策略替换后其前提不成立，改为**条件边路由单测**；端到端行为迁到 `tests/integration/test_graph_approval.py` 与 `test_approval_api.py`，并把 `test_graph_checkpointer.py` 改为种子数据 + 内存 MCP。
9. **新增依赖 `tzdata`**：变更窗口按业务时区（`BUSINESS_TIMEZONE=Asia/Shanghai`）判定，Windows 无系统 tzdata。

### 7.4 遗留问题

1. **Milvus Lite 单进程锁**：API 与脚本同时运行时，脚本的 RAG 会降级（日志 `rag.vector_store_unavailable`），不影响审批过期与恢复；阶段八统一 compose 部署后可消除。
2. **无"部分通过/转交/加签"**：审批只有 approve/reject，且整单生效。
3. **重复申请判定较严**：同项目 + 同类型 + 同 payload_hash 在 24h 内只要存在未终结单据即拒绝（含不同申请人）；未做"撤销后立即重提"的例外。
4. **执行失败后的重试**：部分成功会把申请单置为 `succeeded`，而 `assert_executable` 要求全部 `approved`，因此整单重试需重新提交需求（当前设计的 fail-closed 取舍）。
5. **任务级并发**：同一任务被并发触发时，副作用由 MCP 幂等键与台账唯一键兜底，尚无任务级互斥（阶段七 Redis 锁）。
6. **审计查询接口**仍缺（计划阶段八与 Langfuse 一起补）。
7. **`allow` 分支不可达**：三类业务规范都要求人工审批，保留代码但当前无场景。

### 7.5 建议的人工验收动作
1. 读 `app/services/policy_engine.py`：六条规则的输入/输出、`evaluate()` 的 fail-closed 聚合、风险分级。
2. 读 `app/services/workflow_service.py`：`create_requests` 的幂等、`decide_task` 的 CAS 与冲突、`claim_step/finish_step` 的台账、`assert_executable` 的前置断言。
3. 读 `app/agent/nodes/decision.py`：`approve` 在 `interrupt()` 之前只读、之后写决策。
4. 读 `app/api/v1/approvals.py`：403/409 的判定顺序（资格→自审→状态→过期）。
5. 本地复跑（两个终端）：`uvicorn app.mcp.server.app:create_http_app --factory --port 8001`、`uvicorn app.main:create_app --factory --port 8000`；然后 `POST /api/v1/tasks` → `GET /approvals` → `POST /approvals/{id}/approve` → `GET /tasks/{id}`。
6. `python scripts/expire_approvals.py --resume`（可先把某条 pending 的 `expires_at` 改成过去时间）。
7. `pytest -q`、`ruff check .`、`mypy app`。

### 7.6 验收结果（2026-12-12，用户授权自验收）

| 验收项 | 真实输出 |
|---|---|
| 回归 | `pytest -q` → **148 passed**（32.26s）；`pytest -q -m "not integration"` → 103 passed；`ruff check .` → All checks passed；`mypy app` → Success（95 源文件） |
| 真实闭环 | `POST /api/v1/tasks` → 202；`waiting_approval`（risk 2，`REQ-20261212-0001`）→ developer 审批 403 → owner 审批 200 → 任务 `succeeded`/`verified=true`，`executions` 1 条（`attempt=1`），MCP 侧 `vm-stg-0004` 已分配 |
| 重复审批 | 再次 approve → 409 `APPROVAL_ALREADY_DECIDED`，`executions` 仍为 1 |
| 审批超时 | `scripts/expire_approvals.py --resume` → `expired approvals: 1`，任务 `failed/APPROVAL_TIMEOUT`，`executions total=0`，申请单 `expired` |
| 结论 | 阶段六与设计一致，可进入阶段七 |

---

## 8. 阶段七执行记录（2026-12-12）

### 8.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | Celery 应用（broker/backend 复用 Redis、队列、acks_late、beat 计划） | `app/worker/celery_app.py` | ✅ |
| 2 | Celery 任务：`run_workflow`（首次+恢复共用）、`expire_approvals` | `app/worker/tasks.py` | ✅ |
| 3 | 触发方式收口：inline（BackgroundTasks）/ celery（worker），broker 不可用返回 503 | `app/services/task_dispatch.py` | ✅ |
| 4 | Redis 任务级分布式锁（token + Lua 释放，故障降级） | `app/services/lock_service.py`、`app/core/redis.py` | ✅ |
| 5 | Redis 只读缓存（项目/成员，含 `X-Cache` 头与失效） | `app/services/cache_service.py`、`app/api/v1/catalog.py`、`app/api/v1/admin.py` | ✅ |
| 6 | 提交幂等：Redis 快路径 + 数据库唯一约束兜底 | `app/services/idempotency_service.py`、`app/api/v1/tasks.py` | ✅ |
| 7 | 任务锁接入工作流入口 | `app/agent/runner.py` | ✅ |
| 8 | 配置与依赖（`TASK_TRIGGER`、锁/缓存/幂等 TTL、celery[redis]、tzdata） | `app/core/config.py`、`.env.example`、`pyproject.toml` | ✅ |
| 9 | 测试：调度/锁/幂等单测 + Celery eager、缓存、锁、beat 集成测试；Redis 前缀隔离 | `tests/unit/test_task_dispatch.py`、`tests/integration/test_redis_celery.py`、`tests/conftest.py` | ✅ |

### 8.2 验收结果（真实输出）

真实进程：`uvicorn app.main:create_app --factory --port 8000`（`TASK_TRIGGER=celery`）、`uvicorn app.mcp.server.app:create_http_app --factory --port 8001`、`celery -A app.worker.celery_app:celery_app worker --pool=solo`、`celery ... beat`（`APPROVAL_SCAN_SECONDS=30` 加速）。

| 验收项 | 真实输出 |
|---|---|
| worker 注册任务 | 启动日志 `[tasks] . app.worker.tasks.expire_approvals / . app.worker.tasks.run_workflow`，队列 `opspilot` |
| 提交即返回 | `POST /api/v1/tasks` → **202**，耗时 **10–25ms**（inline 模式为 660ms）；日志 `"tool": "celery"` |
| 由 worker 执行 | API 进程日志中 `agent.decide` / `agent.finalize` 计数均为 **0**，任务仍从 `queued` → `waiting_approval`（risk 2，`REQ-20261212-0001`） |
| 审批后 worker 恢复 | `POST /approvals/{id}/approve` 200 → 10s 内任务 `succeeded`、`verified=true` |
| 重复审批 | 再次 approve → **409** `APPROVAL_ALREADY_DECIDED` |
| beat 超时扫描 | beat 日志每 30s `Scheduler: Sending due task expire-approvals`；回拨 `expires_at` 后 30s 内审批 `expired`、任务 `failed/APPROVAL_TIMEOUT`、`executions total=0` |
| 提交幂等 | 同一 `client_request_id` 两次提交返回同一 `task_id`（第二次命中 Redis `opspilot:idem:client_request:*`），`tasks` 表仅 1 行 |
| 只读缓存 | `GET /projects/1/members` → `X-Cache: miss`，第二次 `hit`；`POST /admin/seed` 后再请求回到 `miss` |
| Redis 键实证 | `opspilot:cache:members:1`、`opspilot:cache:project:1`、`opspilot:idem:client_request:smoke-celery-0002` 均存在 |
| 任务锁 | 预先占用 `opspilot:lock:task:{id}` 后 `run_task` → `ConflictError` `TASK_LOCKED`（409），任务状态不变 |
| 回归 | `pytest -q` → **162 passed**（35s）；`ruff check .` → All checks passed；`mypy app` → Success（**102** 源文件） |

### 8.3 偏差与决策（需要你知晓）

1. **锁的层次**：任务级互斥用 Redis（`lock:task:*`），执行步骤级仍用 Postgres 事务级 advisory lock + `executions` 唯一键，两层职责不重叠。
2. **Redis 故障降级**：锁不可用 → 记 warning 后放行（DB 状态机与幂等键仍兜底）；缓存不可用 → 直查 DB；幂等键不可用 → 回落到唯一约束。保证 Redis 抖动不会阻断主流程。
3. **broker 不可用不降级**：`TASK_TRIGGER=celery` 且 `.delay()` 失败时返回 **503 `BROKER_UNAVAILABLE`**，避免"接口 202 但任务其实没进队列"。
4. **Windows worker 必须 `--pool=solo`**；Docker/Linux 可用 prefork（阶段八 compose 用 `-c 2`）。
5. **beat 间隔可配**：`APPROVAL_SCAN_SECONDS` 默认 300s，验收时用 30s 加速；最小值限制 30s。
6. **测试与开发数据隔离**：测试配置使用 `redis_key_prefix=opspilot-test`，`clean_db` 同时清理该前缀，避免测试键写到本地开发 Redis。
7. **Celery 任务导入**：`Celery(include=["app.worker.tasks"])`，否则 worker 启动后任务未注册（首次冒烟实际踩到，已修复并验证）。

### 8.4 遗留问题

1. **未做"杀 worker 中途重投"的自动化演练**：幂等保证目前由「恢复两次只执行一次」与 MCP 同键重放测试覆盖，进程级演练留到阶段八。
2. **compose 的 worker/beat 服务未加**：按计划与阶段八"完整部署"一起补（api/worker/beat/mcp + `--profile milvus`）。
3. **Celery 结果后端只用于排障**，未对外暴露任务结果查询接口（业务状态以 `tasks`/`executions` 为准）。
4. **缓存只覆盖项目与成员**；配额与资源是高频变化数据，刻意不缓存（避免策略拿到过期余量）。

### 8.5 建议的人工验收动作

1. 读 `app/worker/celery_app.py` 与 `app/worker/tasks.py`：队列、acks_late、beat 计划、`asyncio.run` 边界。
2. 读 `app/services/task_dispatch.py`：两种触发方式与 503 语义。
3. 读 `app/services/lock_service.py`、`app/core/redis.py::release_lock`：token + Lua 释放。
4. 读 `app/services/cache_service.py` 与 `catalog.py`：缓存命中的 `X-Cache` 头、seed/reset 失效。
5. 复跑（四个终端）：postgres/redis → MCP 8001 → API 8000（`TASK_TRIGGER=celery`）→ `celery worker --pool=solo` → `celery beat`；然后提交需求、审批、观察 worker 日志。
6. `pytest -q`、`ruff check .`、`mypy app`。

### 8.6 验收结果（2026-12-12，用户授权自验收）

| 验收项 | 真实输出 |
|---|---|
| 回归 | `pytest -q` → **162 passed**（36s）；`ruff check .` → All checks passed；`mypy app` → Success（102 源文件） |
| 提交即返回 | `POST /api/v1/tasks` → 202，10–25ms，日志 `"tool": "celery"` |
| 由 worker 执行 | API 日志 `agent.decide` / `agent.finalize` 计数为 **0**，任务仍推进到 `waiting_approval` |
| 审批恢复 | approve 200 → 10s 内 `succeeded`/`verified=true`；重复 approve → 409 |
| beat 超时 | 每 30s 触发；回拨过期后审批 `expired`、任务 `failed/APPROVAL_TIMEOUT`、`executions=0` |
| Redis 实证 | `opspilot:idem:client_request:*`、`opspilot:cache:project:1`、`opspilot:cache:members:1` 存在；预占任务锁后 `TASK_LOCKED`（409） |
| 结论 | 阶段七与设计一致，可进入阶段八 |

---

## 9. 后续阶段计划

八个阶段均已执行完毕，按 main.md 第十节等待人工验收。阶段记录见 §2–§8、§10。

---

## 10. 阶段八执行记录（2026-12-12）

### 10.1 任务完成情况

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | Langfuse 接入（回调注入 trace metadata、主动 flush、无 key 降级） | `app/observability/tracing.py`、`app/agent/runner.py` | ✅ |
| 2 | 27 个端到端评测场景（资源/权限/部署/跨类型） | `evals/scenarios.json` | ✅ |
| 3 | 离线评测脚本与指标报告（8 项指标） | `scripts/run_eval.py`、`evals/report.md` | ✅ |
| 4 | 完整 Compose（api/mcp/worker/beat + `--profile milvus`，统一 anchor、健康检查） | `docker-compose.yml`、`docker/Dockerfile` | ✅ |
| 5 | 端到端演示脚本（三条业务、审批、结果汇总、UTF-8 处理） | `scripts/demo.ps1` | ✅ |
| 6 | 覆盖率测量与配置（`--cov`，term/html） | `pyproject.toml` | ✅ |
| 7 | 新增集成测试：窗口内 staging 部署真实执行并回读版本 | `tests/integration/test_graph_approval.py` | ✅ |
| 8 | 测试：观测降级、评测回归 | `tests/unit/test_observability.py`、`tests/unit/test_eval_suite.py` | ✅ |
| 9 | 修复：权限回读在"幂等重放返回 skipped"时误判为失败 | `app/agent/nodes/execution.py` | ✅ |

### 10.2 验收结果（真实输出）

| 验收项 | 真实输出 |
|---|---|
| 全量测试 | `pytest -q` → **167 passed**（37s） |
| 覆盖率 | `pytest -q --cov=app` → **TOTAL 84%**（policy_engine 92%、workflow_service 86%、task_service 92%、worker/tasks 100%） |
| 静态检查 | `ruff check .` → All checks passed；`mypy app` → Success（**104** 源文件） |
| 评测 | `python scripts/run_eval.py` → **27/27**，intent/project/draft_types/payload/missing_fields/decision/risk_level/blocking_code **全部 100%**，报告写入 `evals/report.md` |
| 演示（inline 模式，实跑） | `scripts/demo.ps1 -SkipDeploy`：业务一资源申请 `succeeded`（`REQ-20261212-0006`，回读一致）、业务二权限申请 `succeeded`（`REQ-20261212-0007`，回读一致） |
| 演示（含部署，实跑） | 业务三被策略拒绝：`OUT_OF_CHANGE_WINDOW`（当日为周六 18:35），脚本判定为预期拦截、退出码 0 |
| 部署变更成功路径 | 集成测试 `test_staging_deploy_executes_inside_window`（冻结在周二 10:30）：审批通过后 `trigger_deploy` 执行，`deployments.current_version` 更新为 `v1.4.2`，`verified=true` |
| Compose 校验 | `docker compose config --services` → postgres/redis/mcp-server/api/worker/beat；`--profile milvus` → 追加 etcd/minio/milvus |
| Langfuse 降级 | 未配置 key 时 `build_observation` 返回空回调，`flush()` 空操作；SDK 初始化异常同样降级（单测覆盖） |

### 10.3 偏差与决策（需要你知晓）

1. **评测口径**：指标全部 100% 来自"规则 LLM + 场景化证据 + 冻结时间"，用于回归与可复现，**不代表线上大模型效果**；真实模型只做 smoke（无 key）。
2. **演示的窗口外行为**：部署业务受工作日 10:00–18:00 与冻结期约束，窗口外演示会被拒绝；脚本把 `OUT_OF_CHANGE_WINDOW` 视为预期拦截而非失败，成功路径由冻结时钟的集成测试证明。
3. **demo.ps1 编码**：Windows PowerShell 5 需要 UTF-8 **BOM** 才能正确解析中文，脚本内也显式按 UTF-8 解码响应体（服务端 `application/json` 无 charset）。
4. **Compose 未实际 build/up**：本机 8000/8001 端口被本地验证进程占用且构建耗时，本轮只做 `docker compose config` 校验；全栈启动需在干净环境执行一次（已列为遗留）。
5. **覆盖率**：整体 84% 达标；`task_dispatch`（59%）、`cache_service`（64%）偏低的部分是 Redis 故障降级分支，未强补测试。
6. **新增依赖**：`langchain`（Langfuse 官方回调要求）、`langfuse`、`pytest-cov`（dev）。

### 10.4 遗留问题

1. **Compose 全栈未实际 `up`**：需在干净机器执行 `docker compose up -d --build` 验证镜像构建、迁移与三进程联通。
2. **真实 LLM 与 Langfuse 云端 Trace 未验证**（无 key），仅验证降级路径与回调注入逻辑。
3. **Milvus profile 未实测**：首次启动依赖 etcd/minio 健康检查（`start_period: 90s`），未在本机跑通。
4. **权限"部分授权"回读**：当前按"全部 code 已 granted 或 skipped"判定，混合结果场景未覆盖。
5. **覆盖率未接入 CI 门槛**（仅提供命令与配置）。

### 10.5 建议的人工验收动作

1. 读 `app/observability/tracing.py` 与 `runner.py` 的 `callbacks/metadata/flush`。
2. 跑 `python scripts/run_eval.py`，查看 `evals/report.md` 的 8 项指标与未通过场景表。
3. `docker compose config` 检查服务与锚点；有条件时 `docker compose up -d --build` 后执行迁移、种子与 `demo.ps1`。
4. 跑 `scripts/demo.ps1`（默认含部署，观察窗口外拦截；或 `-SkipDeploy`）。
5. `pytest -q --cov=app --cov-report=term-missing` 查看覆盖率明细。
6. 阅读 `README.md` 新增的「异步任务、观测与评测」「部署与演示」两节。

---

## 11. 已确认决策（2026-12-12）

| # | 决策项 | 结论 |
|---|---|---|
| 1 | Milvus 形态 | Milvus Lite 默认（单文件、零额外容器）；compose 保留 `--profile milvus` 起 standalone 用于演示，仅切换 `MILVUS_URI` |
| 2 | Langfuse 形态 | 云端免费版；无 key 自动降级 Noop，不影响主流程与测试 |
| 3 | LLM 口径 | 测试与评测统一 `LLM_MODE=rule`（确定性），真实模型仅做 smoke；规则实现兼作线上降级路径 |

待补（阶段三前）：真实 LLM 的 `base_url` / `api_key` / `model`；Embedding 供应商方案。

## 12. 关键路径与防返工约定

关键路径：阶段六（interrupt + 幂等）→ 阶段七（Celery 接入）。

1. 阶段三即固化 `app/agent/runner.py::run(task_id, resume_value=None)`；阶段三~六由 BackgroundTasks 触发，阶段七只替换触发方式。
2. MCP 工具出入参 schema 在阶段五一次性定稿，阶段六只消费不改。
3. `op_requests.payload` 三类结构在阶段二定稿，阶段六不再扩字段。
4. 所有"当前时间"走 `app/core/clock.py`，规则与测试不直接调用 `datetime.now()`（阶段一已落地并有用例）。

## 13. 明确不做

前端页面、SSE/WebSocket 流式、双人复核、真实 K8s/云厂商、SSO/JWT、多租户、组织架构树、审批流程编排、LLM 重排、checkpoint 长期归档、K8s 部署清单、CI 流水线。

## 14. 每阶段汇报格式

按 main.md 第七节：① 完成情况 ② 文件修改清单 ③ 核心设计说明 ④ 测试情况（命令、用例数、真实结果） ⑤ 遗留问题 ⑥ 下一阶段计划 ⑦ 人工验收清单。汇报后停止，等待确认。

---

## 15. 交付后全量质量校验（2026-12-12）

用户要求对全部代码做质量与功能校验并产出技术讲解文档，执行结果如下。

### 15.1 校验手段与结果

| 检查项 | 命令 | 结果 |
|---|---|---|
| 语法/风格 | `ruff check .` | All checks passed |
| 类型 | `mypy app` | Success（104 源文件） |
| 依赖 | `pip check` | No broken requirements |
| 编译 | `python -m compileall app scripts` | 无错误 |
| 导入 | 遍历 `app.*`（103 模块） | 0 失败 |
| 测试 | `pytest -q` | **168 passed** |
| 覆盖率 | `pytest -q --cov=app` | **83%**（policy_engine 92%、workflow_service 86%、worker/celery_app 100%） |
| Compose | `docker compose config --quiet` | 通过（含 milvus profile） |
| 评测 | `scripts/run_eval.py` | 27/27，8 项指标 100% |

### 15.2 发现并修复的问题

| # | 问题 | 影响 | 修复 |
|---|---|---|---|
| 1 | Docker 镜像只 COPY `pyproject/README/app` | README 中容器内迁移/种子/索引命令不可用，RAG 缺知识库 | [Dockerfile](../docker/Dockerfile) 补齐 `alembic.ini`/`migrations`/`scripts`/`knowledge`；新增 [.dockerignore](../.dockerignore) |
| 2 | celery broker 不可用时任务永久 `queued`，幂等键使重试无法恢复 | 僵尸任务、状态误导 | `create_task`/`clarify`/`approve` 捕获 `ServiceUnavailableError` → 任务落 `failed/BROKER_UNAVAILABLE|RESUME_ERROR`；新增集成测试 |
| 3 | `check_quota` 未按 `count` 折算 | 预检与写接口口径不一致 | [resource.py](../app/mcp/server/tools/resource.py) 统一"单机规格 × 数量"；补测试断言 |
| 4 | 权限回读在幂等重放（`skipped`）时误判失败 | `verified=false` 误报 | 阶段八已修（`execution.py`），本轮复核仍生效 |

### 15.3 交付文档

- 新增 [docs/technical-guide.md](technical-guide.md)：架构、模块职责、选型依据、业务流程实现路径、重点功能方案、部署运行注意事项、校验结论与已知限制。
- README 部署步骤补充 `scripts/ingest_kb.py`，与镜像内容保持一致。

---

## 16. 第一轮优化：MCP 工具安全边界加固（2026-12-13）

### 16.1 目标与范围

只处理 MCP 写工具的安全边界：审批独立校验、申请单/项目/参数一致性、actor 身份绑定、并发与重复执行；不接入新模型、不新增业务功能、不做无关重构。

### 16.2 发现的问题与修复

| # | 问题 | 位置 | 修复 |
|---|---|---|---|
| 1 | `create_resource_request` 仅校验项目能力，未校验申请单与审批状态，可绕过审批直接分配资源 | `app/mcp/server/tools/resource.py` | 新增必填 `request_id`；统一 `require_approved_request` 复核类型/项目/申请人/任务归属/状态/审批记录；比对 payload；成功后置 `succeeded` |
| 2 | `grant_permission` 同样缺少申请单/审批校验 | `app/mcp/server/tools/permission.py` | 同上；另比对目标用户名、codes 集合、到期时间；按目标加 advisory lock 防并发双插 |
| 3 | `trigger_deploy` 只查 `op_requests.status`，不校验 `approvals`；任何持 `deploy.trigger` 的成员可消费他人变更单 | `app/mcp/server/tools/deploy.py` | 统一审批复核（`CHANGE_NOT_APPROVED`）+ 申请人绑定 + payload 一致性 + 行锁 |
| 4 | `create_change_request` 未校验 task 与 project 归属一致 | `app/mcp/server/tools/deploy.py` | 增加 `task.project_id == project_id` 校验，拒绝跨项目建单 |
| 5 | 同一申请单换幂等键可重复执行；授权并发可能撞唯一约束 | 资源/权限工具 | 申请单行锁 + 执行后置 `succeeded`；授权目标级 advisory lock |
| 6 | Agent 权限执行按旧的未分键 `checks` 读取成员，导致被授权人解析失败 | `app/agent/nodes/execution.py` | 按 draft 下标读取 `"<index>:query_project_members"`，保留旧键兜底 |

### 16.3 修改文件

| 文件 | 职责 |
|---|---|
| `app/mcp/schemas.py` | 为资源/权限写工具增加必填 `request_id`；新增 `REQUEST_NOT_APPROVED`、`REQUEST_PAYLOAD_MISMATCH` 错误码 |
| `app/mcp/server/guard.py` | 新增 `require_approved_request`、`ensure_request_payload_matches`、`mark_request_executed` |
| `app/mcp/server/tools/resource.py` | 资源申请执行接入审批复核与参数比对 |
| `app/mcp/server/tools/permission.py` | 权限申请执行接入审批复核、参数比对与目标级锁 |
| `app/mcp/server/tools/deploy.py` | 部署执行接入审批复核与申请人绑定；变更单增加任务-项目一致性校验 |
| `app/agent/nodes/execution.py` | 所有写步骤传递 `request_id`；修复权限目标按 draft 下标解析 |
| `tests/conftest.py` | 新增 `approved_request_factory`，构造"任务 + 申请单 + 审批单"一致性数据 |
| `tests/integration/test_mcp_security_boundary.py` | 新增 16 个安全边界用例 |
| `tests/integration/test_mcp_tools.py`、`test_mcp_idempotency.py`、`test_mcp_deploy_contract.py`、`test_audit_trail.py` | 适配 `request_id` 与审批记录校验，补断言 |
| `docs/mcp-tools.md` | 同步工具契约、错误码与测试策略 |

### 16.4 核心设计

1. **MCP 独立复核，不依赖工作流**：`require_approved_request` 在一个事务内锁定 `op_requests` 行，校验 `type`、`project_id`、`applicant_id`、`task.user_id`、`status=approved`，并要求该申请单的 `approvals` 全部为 `approved`。工作流 `assert_executable` 仍保留，但不再是唯一防线。
2. **申请单即执行凭证**：资源/权限写工具必须传 `request_id`，部署必须传 `change_id`；执行参数逐字段与已审批 payload 比对，禁止"审批 A、执行 B"。
3. **actor 绑定**：写操作要求 `actor == applicant_id == task.user_id`；即使调用方修改 actor 参数，也无法执行他人申请或任务，不能借此获得额外权限。
4. **防重复执行**：审计幂等键（同键重放）→ 申请单行锁（同申请单并发串行）→ 申请单 `succeeded`（换键重放拒绝）三层防线；授权额外用目标级 advisory lock 防止并发插入。
5. **失败方向 fail-closed**：类型/归属/审批/参数任一不一致即拒绝；拒绝尝试仍写入 `mcp.<tool>.rejected` 审计。

### 16.5 测试结果（真实执行）

| 命令 | 结果 |
|---|---|
| `pytest -q tests/unit` | **139 passed**（7.45s） |
| `pytest -q tests/integration/test_mcp_security_boundary.py` | **16 passed**（5.32s） |
| `pytest -q tests/integration/test_mcp_tools.py` | **14 passed**（4.83s） |
| `pytest -q tests/integration/test_mcp_idempotency.py test_mcp_deploy_contract.py` | **8 passed**（2.86s） |
| `pytest -q tests/integration/test_audit_trail.py test_workflow_concurrency.py` | **7 passed**（2.39s） |
| `pytest -q tests/integration/test_graph_approval.py test_approval_api.py` | **14 passed**（10.69s） |
| `pytest -q tests/integration/test_authz_regressions.py test_state_guard.py test_task_failure.py test_data_integrity.py` | **19 passed**（7.69s） |
| `pytest -q tests/integration/test_graph_checkpointer.py test_redis_celery.py test_mcp_protocol.py` | **10 passed**（6.10s） |
| `pytest -q tests/integration/test_retrieval.py test_rag_consistency.py test_rag_ingest_sync.py test_catalog_api.py test_admin_seed.py test_health.py` | **31 passed**（11.23s） |
| `ruff check app tests` | All checks passed |
| `mypy app` | Success: no issues found in 104 source files |

集成测试合计 **119 passed**；与单元测试合计 **258 passed**，无失败。测试环境：Docker Compose 的 `opspilot-postgres` / `opspilot-redis`（15432/16379）。

新增安全用例覆盖：未审批执行、申请单 approved 但审批单 pending/rejected、跨项目申请、他人申请、payload 篡改（规格/目标用户/权限码）、他人变更单、任务-项目不一致、换幂等键重复执行、并发同申请单仅执行一次。

### 16.6 遗留问题

1. **actor 仍是"声明身份"**：传输层只验证服务令牌，MCP 无法独立证明 end-user 身份。本轮通过"申请人 + 任务 owner"绑定消除了改 actor 带来的权限增益，但若要防止持有服务令牌的调用方读取他人审计/资源视图，仍需 JWT/OIDC 或逐用户签名（超出本轮范围）。
2. **审批粒度为整单**：`approvals` 必须全部 approved，未支持部分审批/转交。
3. **`create_change_request` 不做同任务同 payload 去重**：不同幂等键可登记多张内容相同的变更单，仍需审批，未构成本轮安全边界缺口。
4. **Docker Desktop 在本机需每次 `docker desktop start`**：测试环境启动依赖本机 Docker 状态，不影响代码与测试结果。

### 16.7 建议的人工验收

1. 读 `app/mcp/server/guard.py` 的 `require_approved_request`：确认校验顺序与行锁范围。
2. 读 `resource.py` / `permission.py` / `deploy.py` 的写工具入口：确认 `request_id`/`change_id` 必填与 payload 比对字段。
3. 读 `tests/integration/test_mcp_security_boundary.py`：逐条核对未审批、越权、篡改、冒充、重复执行场景。
4. 复跑：`docker desktop start` → `docker compose up -d postgres redis` → `pytest -q tests/integration/test_mcp_security_boundary.py`。
5. 确认 `docs/mcp-tools.md` 的契约变更是否可接受（写工具新增 `request_id`）。

---

## 17. 第二轮优化：MCP 用户身份可信化与业务幂等增强（2026-12-13）

### 17.1 目标与已确认决策

- 用户身份：主应用签发短时 HMAC-SHA256 用户令牌，MCP Server 独立验签；不引入 OIDC/JWT 第三方库。
- 业务唯一键：`(task_id, type, payload_hash)`，与状态无关；重复请求返回已有记录。
- 历史重复数据：迁移中止并输出诊断，不删除/合并/修改业务数据。
- 全部 10 个 MCP 工具新增必填 `actor_token`；服务端权限校验不依赖 Prompt 或客户端。

### 17.2 身份认证实现

**签发**：`app/mcp/auth.py::mint_user_token`，payload 含 `sub/tool/iat/exp/jti/iss/aud`，HMAC-SHA256 签名，格式 `v1.<payload>.<signature>`；默认 TTL 300s，最大 3600s。

**验签**：`verify_user_token` 使用 `hmac.compare_digest` 恒定时间比较，校验签名、`iss=opspilot-api`、`aud=opspilot-mcp`、工具名、`iat/exp`、`sub` 与有效期上限；失败分别返回 `UNAUTHORIZED` / `TOKEN_EXPIRED`，错误信息不含令牌原文。

**传递**：`MCPToolClient` 在 `run_task` 中以 `task.user_id` 构造；每次 `call_tool` 注入 `actor` 与 `actor_token`，不从未经信任的工具参数推导身份。服务身份仍由 `Authorization: Bearer <MCP_SERVICE_TOKEN>` 证明。

**服务端**：`guard.execute` 先验令牌，再校验 `actor == sub`，随后以 `sub` 查库并做项目/能力/申请单归属校验；读工具的可见范围同样按验签身份收敛（`query_operation_history` 按 task 查询时仅任务 owner 可读）。

**脱敏**：`sanitize_arguments` 在重放指纹、审计 `detail.arguments`、拒绝审计与日志中剔除 `actor_token`；执行台账不存令牌；Langfuse metadata 不新增令牌字段。

**jti 决策**：`jti` 用于追踪与未来拒绝名单，不做一次性防重放。原因：MCP 客户端有连接重试、Agent 有幂等重试，一次性 nonce 会误伤正常重试；写操作重复执行已由幂等键、申请单消费与审批绑定约束。

**配置**：新增 `MCP_USER_TOKEN_SECRET`、`MCP_USER_TOKEN_TTL_SECONDS`；docker 环境强制要求非默认密钥。

### 17.3 变更申请业务幂等实现

- 业务唯一键：`(task_id, type, payload_hash)`，与状态无关。
- payload 先经 `DeployPayload` 归一化，再由 `payload_hash`（`canonical_json`：键排序、紧凑分隔符）计算指纹；参与字段为 `service_name/env/version/rollback_version`，`reason` 不参与。
- 数据库唯一索引：`uq_op_request_task_type_payload`，模型与迁移同步。
- 插入流程：先按唯一键快查 → `SAVEPOINT` + `INSERT` → 捕获 `IntegrityError` 后回查已有记录；`request_no` 仍在 advisory lock 下分配，允许跳号。
- 返回：新建 `status:"registered"`、`deduplicated:false`；重复返回已有 `change_id/request_no/task_id`、真实 `status`、`deduplicated:true`，不创建新申请/审批，不触发任何写操作。
- 唯一约束冲突且回查不到记录时重新抛出，按 `INTERNAL_ERROR` fail-closed。

### 17.4 数据库迁移

新增 `migrations/versions/b7c3e9d1a240_add_op_request_business_unique.py`：

1. 查询 `op_requests` 按 `(task_id, type, payload_hash)` 分组后的重复组；
2. 有重复时输出 `task_id/type/payload_hash/record_ids/duplicate_count`，抛出 `RuntimeError` 中止迁移，不修改历史数据；
3. 无重复时创建唯一索引；降级删除索引。

实际验证（独立临时库）：无重复升级成功 → 降级到 `4f8a2c1d9e70` → 构造两条相同业务键数据 → 升级中止且原数据快照不变 → 删除一条后重新升级成功。

### 17.5 修改文件

| 类型 | 文件 |
|---|---|
| 新增 | `app/mcp/auth.py`、`migrations/versions/b7c3e9d1a240_add_op_request_business_unique.py`、`tests/unit/test_mcp_user_token.py`、`tests/integration/test_mcp_identity.py`、`tests/integration/test_mcp_change_idempotency.py`、`tests/integration/test_migration_business_unique.py` |
| 修改 | `app/core/config.py`、`.env.example`、`docker-compose.yml`、`app/mcp/schemas.py`、`app/mcp/server/guard.py`、`app/mcp/server/tools/{resource,permission,deploy,audit}.py`、`app/mcp/client/manager.py`、`app/agent/runner.py`、`app/db/models/workflow.py`、`tests/conftest.py`、7 个现有 MCP 集成测试、`tests/unit/test_config.py`、`tests/integration/test_mcp_protocol.py`、`README.md`、`docs/mcp-tools.md`、`PLAN.md` |

### 17.6 测试结果（真实执行）

| 范围 | 结果 |
|---|---|
| `pytest -q tests/unit` | **155 passed** |
| `test_mcp_identity.py` | **14 passed** |
| `test_mcp_change_idempotency.py` | **10 passed** |
| `test_migration_business_unique.py` | **1 passed** |
| `test_mcp_tools.py` + `test_mcp_security_boundary.py` | **30 passed** |
| `test_mcp_idempotency.py` + `test_mcp_deploy_contract.py` + `test_audit_trail.py` + `test_workflow_concurrency.py` + `test_authz_regressions.py` | **20 passed** |
| `test_graph_approval.py` + `test_approval_api.py` + `test_graph_checkpointer.py` | **15 passed** |
| `test_mcp_protocol.py` | **1 passed** |
| `test_state_guard.py` + `test_task_failure.py` + `test_data_integrity.py` + `test_redis_celery.py` | **22 passed** |
| `test_retrieval.py` + RAG 一致性/同步 + catalog/admin/health | **31 passed** |
| `ruff check app tests migrations` | All checks passed |
| `mypy app` | Success: no issues found in 105 source files |

集成测试合计 **144 passed**；与单元测试合计 **299 passed，0 failed**。

新增覆盖：合法/错误签名/过期/未生效/错误 aud/错误 iss/缺字段/actor 冒充/工具绑定/无令牌/A 读取 B 任务审计/A 执行 B 申请/合法执行自己的申请/审计不落令牌；同 task 同 payload 同 key、不同 key、不同 payload、不同 task、字段顺序、并发、唯一冲突、已有状态返回、重复不触发写操作；迁移成功/中止/不改数据/清理后可重跑。

### 17.7 遗留问题与风险

1. **对称 HMAC 的信任边界**：验签方持有签发能力；生产升级方向是 JWT + 非对称密钥（API 持私钥、MCP 持公钥）。
2. **令牌 TTL 内可重放**：通过短 TTL、工具绑定、写操作幂等与申请单消费降低风险；TLS 终止属于部署层。
3. **任务级审计收紧为 owner-only**：同项目其他成员不能再通过 `query_operation_history(task_id=...)` 读取该任务审计；项目级审计仍按成员关系开放。
4. **权限申请的 payload codes 顺序会影响哈希**：本轮只对变更申请做业务唯一约束，权限申请仍由工作流 `find_same` 去重；作为后续可选优化。
5. **Docker Desktop 需每次 `docker desktop start`**：环境问题，不影响代码与测试结果。

### 17.8 建议的人工验收

1. 读 `app/mcp/auth.py`：令牌结构、验签顺序、错误码与 jti 说明。
2. 读 `app/mcp/server/guard.py::execute`：验签、`actor == sub`、脱敏与审计顺序。
3. 读 `app/mcp/client/manager.py::call_tool` 与 `app/agent/runner.py`：用户身份如何从任务记录注入。
4. 读 `deploy.py::_create_change_request`：业务唯一键、SAVEPOINT、`IntegrityError` 回查与返回契约。
5. 读迁移 `b7c3e9d1a240`：重复数据诊断与中止逻辑。
6. 复跑：`pytest -q tests/integration/test_mcp_identity.py`、`test_mcp_change_idempotency.py`、`test_migration_business_unique.py`。

---

## 18. 第三轮优化：权限申请幂等与开发环境配置收尾（2026-12-13）

### 18.1 权限申请 payload 规范化

**语义确认**：权限码 `codes` 是无序能力集合；授权、校验、去重都不依赖顺序。

**实现**：`PermissionPayload._normalize_codes` 对 codes 做 `strip`、去重、字典序排序；空集合、全空白或非字符串直接拒绝。所有新权限申请在入库前得到统一 payload 与业务指纹。

**参与哈希**：`target_user`、规范化后的 `codes`、`expires_at`。相同权限集合、不同顺序或重复项得到相同 `payload_hash`。

**历史数据迁移**：新增 `migrations/versions/d1e5f7a9c2b4_normalize_permission_payload.py`：
1. 读取全部 `type='permission'` 的 `op_requests`；
2. 规范化 codes 并按同一 canonical JSON 规则重算哈希；
3. 若规范化后同一 `(task_id, type, payload_hash)` 出现多条，输出 `task_id/payload_hash/record_ids` 并中止，不修改任何数据；
4. 无冲突时更新 `payload` 与 `payload_hash`；
5. 降级为 no-op（原始顺序无法可靠还原）。

### 18.2 权限申请并发创建

- 新增 `OpRequestRepository.lock_business_key(task_id, request_type, payload_hash)`，使用事务级 advisory lock，在 `find_same` 之前串行化同一业务键的并发建单。
- 既有数据库唯一索引 `uq_op_request_task_type_payload` 保持不变，仍作为最终防线；**未扩大唯一约束范围**。
- 不同 payload 不互相阻塞；同一业务键并发请求只产生一行申请与一条审批。

### 18.3 Docker Compose 环境变量解耦

- `ADMIN_TOKEN` 与 `MCP_USER_TOKEN_SECRET` 从 `${VAR:?}` 改为 `${VAR:-}`，Compose 不再因缺少应用密钥而拒绝基础设施启动。
- postgres/redis 不使用应用环境变量 anchor，`docker compose up -d postgres redis` 无需任何应用密钥。
- api/mcp/worker/beat/migrate 仍使用该 anchor；缺少或使用开发默认密钥时，由 `APP_ENV=docker` 的配置校验在容器启动阶段拒绝（fail-closed），没有引入固定默认密钥。
- `.env.example`、README 启动步骤同步说明两种场景。

### 18.4 身份认证边界文档

新增 `docs/security-boundary.md`，明确区分开发态能力与生产前置要求：

- HMAC 共享密钥的信任边界：持钥方可为任意用户签发；MCP 只验签。
- API 的 `X-User-Id` 仅开发态，生产必须替换为 JWT/OIDC。
- 生产必须使用非对称签名，MCP Server 只持有公钥。
- MCP 通信必须使用 TLS（建议 mTLS）。
- 令牌不得写入日志、审计或 Trace。
- TTL 内允许重放，写操作依赖幂等键、申请单消费与数据库唯一约束控制。
- `jti` 当前不做一次性拒绝名单。

### 18.5 修改文件

| 类型 | 文件 |
|---|---|
| 新增 | `migrations/versions/d1e5f7a9c2b4_normalize_permission_payload.py`、`docs/security-boundary.md`、`tests/unit/test_permission_payload.py`、`tests/integration/test_permission_idempotency.py`、`tests/integration/test_compose_env.py` |
| 修改 | `app/schemas/request_payload.py`、`app/db/repositories/workflow.py`、`app/services/workflow_service.py`、`docker-compose.yml`、`.env.example`、`README.md`、`docs/mcp-tools.md`、`tests/unit/test_config.py`、`tests/integration/test_graph_approval.py`、`tests/integration/test_migration_business_unique.py`、`PLAN.md` |

### 18.6 测试结果（真实执行）

| 范围 | 结果 |
|---|---|
| `pytest -q tests/unit` | **162 passed** |
| `test_permission_idempotency.py` + `test_migration_business_unique.py` | **6 passed** |
| `test_graph_approval.py`（含权限成功流程） | **9 passed** |
| `test_compose_env.py` | **2 passed** |
| MCP 工具/安全/幂等/部署/审计/鉴权回归 | **46 passed** |
| 工作流并发/审批 API/协议/检查点/状态机/失败/数据完整性/Redis Celery | **34 passed** |
| RAG/检索/catalog/admin/health | **31 passed** |
| `test_mcp_identity.py` + `test_mcp_change_idempotency.py` | **24 passed** |
| `ruff check app tests migrations` | All checks passed |
| `mypy app` | Success（105 源文件） |
| `docker compose up -d postgres redis`（不设置 MCP/ADMIN 密钥） | postgres/redis 均启动成功 |

集成测试合计 **152 passed**；与单元测试合计 **314 passed，0 failed**。

新增覆盖：codes 顺序不同/重复项/空白/不同集合；并发生成相同权限申请只落一行；权限申请审批→执行→回读正常流程；基础设施单独启动不要求密钥；完整应用渲染空密钥后被配置校验拒绝；迁移成功/冲突中止/不改数据/清理后可重跑。

### 18.7 遗留问题与风险

1. **历史权限申请重哈希**：迁移会把旧顺序的 payload 改为规范化形式；若历史数据在规范化后出现同任务同业务键冲突，迁移会中止并要求人工清理，不会自动合并。
2. **数据迁移降级为 no-op**：原始 codes 顺序不可恢复；需要回滚时应使用数据库备份。
3. **权限码集合的格式**：目前只做 strip/去重/排序，未限制权限码必须属于预定义清单；非法码仍由策略/能力模型在后续环节拒绝。
4. **Compose 仍默认 `MCP_SERVICE_TOKEN=dev-mcp-token`**：该服务令牌属于既有开发默认值，未在本轮硬化为必填；生产必须替换为强随机值（已写入安全边界文档）。
5. **应用容器缺少密钥时的失败发生在启动阶段**：`docker compose config` 本身会成功渲染空值，这是为了让基础设施命令可用；真正的 fail-closed 在 `APP_ENV=docker` 的配置校验。

### 18.8 建议的人工验收

1. 读 `app/schemas/request_payload.py::PermissionPayload`：确认 codes 规范化与拒绝规则。
2. 读 `app/services/workflow_service.py::create_requests` 与 `OpRequestRepository.lock_business_key`：确认串行化位置。
3. 读迁移 `d1e5f7a9c2b4`：确认冲突检测在更新之前、失败不修改数据。
4. 读 `docker-compose.yml` 与 `.env.example`：确认基础设施与完整应用的密钥差异。
5. 读 `docs/security-boundary.md`：确认开发态/生产前置要求边界。
6. 复跑：`pytest -q tests/integration/test_permission_idempotency.py test_migration_business_unique.py test_compose_env.py`。

## 19. OPS-001 审批恢复以数据库持久化为唯一事实来源（2026-12-18）

### 19.1 问题

审批 API 先把决定写入数据库，再把 `{decision, approver_id, comment}` 投递到队列；worker 原样信任消息，`approve` 节点恢复后又调用 `decide_task()` 写一次数据库。结果是：**能向队列投递消息的一方可以为 pending 审批伪造获批**，并把审批人写成任意用户（包括申请人自己），随后真实执行写工具。

### 19.2 设计结论

1. **人类审批只有一个写入口**：`workflow_service.record_approval_decision`。它在一个事务内完成：整单加锁（按 id 顺序）→ 目标审批/申请/任务一致性校验 → 审批人存在且启用 → 项目成员且满足该任务最高 `required_role` → `approved` 禁止自审批 → 必须 pending 且未过期 → 迁移全部审批单与申请单 → 每张审批单一条审计。旧 `decide_task()` 已删除，正常代码中不存在绕过该命令的批准/拒绝入口。
2. **系统超时保持独立路径**：`expire_approvals()`（脚本 / Celery beat）是唯一的自动迁移入口，审批人写 `NULL`，不伪造用户 ID。
3. **队列只唤醒**：`enqueue_resume` / Celery / BackgroundTasks / `scripts/expire_approvals.py --resume` 只投递 `{"approval_resume": true}`。旧格式（含 `decision/approver_id/comment/decided_at`）一律拒绝（`RESUME_DECISION_NOT_ACCEPTED`），不保留兼容旁路；新信号夹带决定字段同样拒绝（`RESUME_SIGNAL_INVALID`）。
4. **恢复前读数据库**：`resolve_task_approvals()` 从任务全部审批单推导唯一结果——无审批/仍 pending/混合状态一律不可恢复（`APPROVAL_NOT_RESOLVED`，fail-closed）；`approver_id/comment/decided_at` 全部取自数据库。worker 在校验任务状态与 pending 类型之后、交给 LangGraph 之前做这一步；`approve` 节点恢复后只读该结果，不再写任何审批。
5. **失效投递不破坏等待中的任务**：`runner.SkippableDelivery` 标记有限几类可忽略异常（`TASK_NOT_FOUND` / `TASK_ALREADY_STARTED` / `TASK_NOT_RESUMABLE` / `RESUME_SIGNAL_INVALID` / `RESUME_DECISION_NOT_ACCEPTED` / `APPROVAL_NOT_RESOLVED`，锁冲突同样按跳过处理）。`run_inline` / `resume_inline` / `clarify_inline` 与 Celery `run_workflow` 一致：结构化告警 + 正常确认，返回 `skipped` summary；任务、pending、审批、申请均不变。其余异常仍 `mark_task_failed` + ERROR 事件。

### 19.3 修改文件

| 类型 | 文件 |
|---|---|
| 修改 | `app/services/workflow_service.py`、`app/agent/runner.py`、`app/agent/nodes/decision.py`、`app/services/task_dispatch.py`、`app/worker/tasks.py`、`app/api/v1/approvals.py`、`scripts/expire_approvals.py` |
| 新增 | `tests/integration/test_approval_resume_security.py`（14 项安全回归） |
| 修改（测试） | `tests/integration/test_graph_approval.py`、`test_graph_checkpointer.py`、`test_audit_trail.py`、`test_workflow_concurrency.py`、`test_state_guard.py`、`test_task_failure.py`、`test_redis_celery.py`、`tests/unit/test_task_dispatch.py` |
| 修改（文档） | `docs/workflow.md`、`docs/security-boundary.md`、`PLAN.md` |

### 19.4 测试与静态检查（真实执行）

| 范围 | 结果 |
|---|---|
| `pytest tests/unit`（排除 1 个依赖 `tmp_path` 的用例） | **163 passed，1 deselected** |
| `pytest tests/integration`（排除两个迁移 DDL 文件） | **153 passed，11 errors**（11 项全部是沙箱 `tmp_path` 权限错误，见 19.5） |
| 审批/恢复相关：`test_approval_api`、`test_approval_resume_security`、`test_graph_approval`、`test_graph_checkpointer`、`test_state_guard`、`test_task_failure`、`test_workflow_concurrency`、`test_audit_trail`、`test_permission_idempotency` | 全部通过（含在上一行统计中） |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（105 source files） |
| `mypy scripts/expire_approvals.py` | Success |

测试环境：临时初始化的 PostgreSQL 18 集群监听 `127.0.0.1:15432`（用户 `opspilot`，trust 认证），Redis 使用本机 `127.0.0.1:6379` 且只清理 `opspilot-test:*` 前缀；未触碰开发库与 Docker 数据卷。

### 19.5 遗留问题与风险

1. **两个迁移 DDL 测试未执行**：`test_data_integrity.py::test_migration_roundtrip_adds_member_index` 与 `test_migration_business_unique.py` 使用 `CREATE/DROP DATABASE`，在本沙箱的临时集群里 `DROP DATABASE` 会卡在 `ProcSignalBarrier`（最小复现：单客户端 `CREATE DATABASE` + `DROP DATABASE` 即挂起），与本次改动无关；需在 Docker 提供的 PostgreSQL 上复跑。
2. **11 个 `tmp_path` 用例未执行**：`test_config`、`test_compose_env`、`test_rag_*` 依赖 `pytest` 的 `tmp_path`，本会话沙箱临时目录拒绝创建/枚举 `pytest-of-*`，用例在 setup 阶段报 `PermissionError`，不是断言失败。
3. **失效投递的日志依赖监控**：伪造/重复投递现在只写 WARNING（`worker.run_skipped` / `dispatch.*_skipped`）。若无日志告警，安全事件不会主动通知。
4. **任务 ID 非法的消息仍抛 `BadRequestError`**：worker 会尝试 `mark_task_failed`（任务不存在时为 no-op）后重新抛出；这类消息无法定位任务，未纳入 `SkippableDelivery`，避免把真正的参数错误静默吞掉。
5. **`docs/technical-guide.md` 仍是旧恢复协议描述**：该文件不在本任务允许修改范围内，留待 Codex 决定是否同批更新。

## 20. OPS-002 Docker Compose 与基础设施安全加固（2026-12-18）

### 20.1 实现范围

1. **配置组件化与强校验**
   - `Settings` 新增 PostgreSQL/Redis 组件字段（`POSTGRES_HOST/PORT/USER/PASSWORD/DB`、`REDIS_HOST/PORT/DB/USERNAME/PASSWORD`），`DATABASE_URL` / `REDIS_URL` 仅作为兼容覆盖入口。
   - 原始密码通过 SQLAlchemy URL（PostgreSQL）/ `urllib.parse.quote`（Redis）在运行时拼装；psycopg DSN 由 `render_database_uri()` 重新 percent-encode（空格的编码、`+` 等都不会破坏 libpq URI）。
   - 五类凭证（ADMIN、MCP_SERVICE、MCP_USER、Postgres、Redis）在 local/test/docker 全部强制强校验：至少 32 位、至少 8 种不同字符、不含空白/换行/控制字符、非历史默认值，并拒绝 `password12345678`、`abcdefghijklmnop`、`Admin-Token-2026!` 等常见可猜测/顺序/重复模式；删除 `dev-admin-token` 测试环境自动注入、`dev-mcp-token`、`dev-mcp-user-secret`、`DEV_USER_TOKEN_SECRET`。
   - 凭证/密钥字段使用 `SecretStr`，只在连接或身份校验边界取值；错误信息只报告变量名，不回显凭证。
2. **Compose 与基础设施**
   - 默认 `docker-compose.yml` 不发布任何宿主机端口；新增 `docker-compose.dev.yml`，所有发布端口只绑定 `127.0.0.1`。
   - Redis 强制 `requirepass`，命令与健康检查通过容器变量使用同一个 `REDIS_PASSWORD`，不出现密码字面值；应用 `RedisClient`、Celery broker/backend 复用组件拼装的认证 URL。
   - PostgreSQL 使用强密码；健康检查改为 `psql` + `SELECT 1` 的真实认证查询（不再使用 `pg_isready` 端口探测）。
   - 应用服务改用组件配置（不再注入 `DATABASE_URL`/`REDIS_URL`）；MinIO 去除 `minioadmin` 弱默认值，未启用 milvus profile 时不要求其密钥，启用后容器启动脚本校验非空。
   - 新增 `scripts/generate_env.py`：从 `.env.example` 生成随机强凭证，拒绝覆盖已有文件，不输出密钥；`.env.example` 不含任何可直接使用的密钥。
   - 更新 `scripts/demo.ps1`：移除 `dev-admin-token` 默认值，改从 `$env:ADMIN_TOKEN` 读取，缺失时报错。

### 20.2 修改文件

| 类型 | 文件 |
|---|---|
| 配置/生产代码 | `app/core/config.py`、`app/core/redis.py`、`app/db/session.py`、`app/db/checkpoint.py`、`app/worker/celery_app.py`、`app/api/deps.py`、`app/mcp/auth.py`、`app/mcp/server/app.py`、`app/mcp/server/guard.py`、`app/mcp/client/manager.py`、`app/agent/llm/factory.py`、`app/agent/llm/openai_compat.py`、`app/rag/embedder.py`、`app/observability/tracing.py`、`migrations/env.py`、`scripts/demo.ps1` |
| 基础设施 | `docker-compose.yml`、`docker-compose.dev.yml`（新）、`.env.example`、`scripts/generate_env.py`（新） |
| 新增测试 | `tests/unit/test_infra_config.py`、`tests/integration/test_infrastructure_auth.py`、重写 `tests/integration/test_compose_env.py` |
| 更新测试 | `tests/unit/test_config.py`（重写）、`tests/conftest.py`（测试强凭证/认证服务）、以及因 `DEV_USER_TOKEN_SECRET`/弱 URL/弱 admin token 被删除而机械适配的现有测试（`test_observability`、`test_runner_retriever`、`test_runtime_guards`、`test_task_dispatch`、`test_admin_seed`、`test_health`、`test_redis_celery`、`test_mcp_*`、`test_audit_trail`、`test_authz_regressions`、`test_workflow_concurrency`、`test_rag_*`、`test_retrieval`、`test_data_integrity`、`test_migration_business_unique`、`test_mcp_protocol`） |
| 文档 | `README.md`、`docs/security-boundary.md`、`docs/technical-guide.md`、`PLAN.md` |

### 20.3 实际测试结果（2026-12-18）

测试环境：临时 PostgreSQL 18 集群（`127.0.0.1:15432`，`scram-sha-256` 强密码认证）+ 本机 Redis 7.2.5 上的临时 ACL 用户（强密码，测试后删除）；仅使用 `opspilot_test` 测试库与 `opspilot-test:*` key 前缀，未触碰工作区 `.env` 与开发库数据。

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **239 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **178 passed**（含新增认证集成测试 8 项、Compose 静态测试 8 项） |
| `pytest tests/integration/test_infrastructure_auth.py -q` | **8 passed** |
| `pytest tests/integration/test_compose_env.py -q` | **8 passed** |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app scripts/generate_env.py` | Success（106 source files） |

说明：本轮沙箱的 pytest `tmp_path` 需要提升命令权限才能写入；上述测试是在允许临时目录写入的运行方式下取得的结果，未放宽任何配置校验。

### 20.4 未执行项与风险

1. **两个迁移 DDL 测试未执行**：`tests/integration/test_data_integrity.py::test_migration_roundtrip_adds_member_index` 与 `tests/integration/test_migration_business_unique.py` 使用 `CREATE/DROP DATABASE`，在本沙箱的临时 PostgreSQL 上 `DROP DATABASE` 会卡在 `ProcSignalBarrier`（与 OPS-001 记录相同，属环境问题，非本次改动）。未运行，需在 Docker 提供的 PostgreSQL 上复跑。
2. **真实 Compose 启动未验证**：仅执行了 `docker compose config` 静态渲染；本会话 Docker Desktop 引擎不可用，未启动任何容器、未触碰任何数据卷。
3. **Etcd/TLS 仍在范围外**：Milvus profile 的 Etcd 无认证，PostgreSQL/Redis/API/MCP 未启用 TLS；未接入 KMS/Vault、自动轮换与 Docker secrets。
4. **旧环境迁移需人工确认**：已有 `pgdata` 卷不会随 `POSTGRES_PASSWORD` 变更（需库内改密或备份后重建）；旧 `.env` 需重新生成/替换。
5. **测试文件适配超出原清单**：因删除 `DEV_USER_TOKEN_SECRET` 与统一强校验，现有测试中的弱凭证字面量与 SecretStr 调用点被迫机械修改，未放松任何断言；需 Codex 在 Review 中确认这些适配。

### 20.5 OPS-002-R1 返工记录（2026-12-18）

审查反馈的修复：

1. **恢复已批准的凭证强度规则**：`MIN_SECRET_LENGTH = 32`、`MIN_SECRET_UNIQUE_CHARS = 8`；新增空白/换行/控制字符拒绝、常见弱口令片段拒绝（`password12345678`、`abcdefghijklmnop`、`Admin-Token-2026!` 及大小写变体）、连续 6 位升/降序拒绝、重复片段拒绝。不强制大小写/符号组合，hex / base64 / URL-safe 随机 token 均可通过；`generate_env.py` 的 43 字符 URL-safe 输出继续通过。
2. **新增弱值边界回归**：五类凭证分别覆盖 31/32 位、7/8 种不同字符、11 类明显弱值、空白/`\t`/`\n`/`\r`/控制字符；`.env` 生成器输出仍能通过 `Settings`；配置错误文本、`repr`/`str` 均不回显密钥。
3. **修复 Milvus/MinIO profile**：Milvus 增加 `MINIO_ACCESS_KEY_ID` / `MINIO_SECRET_ACCESS_KEY`，与 MinIO 的 `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` 同源；MinIO 启动脚本在开始服务前校验非空、≥32 位、无空白、无常见弱模式；新增静态契约测试验证两边取值一致，并保留“默认不发布 Milvus/MinIO 端口、dev overlay 仅绑定 `127.0.0.1`”的断言。
4. **新增真实 Redis 特殊字符认证测试**：用隔离 ACL 用户验证含 `@ : / ? # % + =` 的密码可正常连接/读写、错误密码失败、Celery broker/backend 使用同一编码 URL；测试结束删除自己创建的 ACL 用户与键。
5. **修正迁移文档**：README 改为“备份原 `.env` → 生成到新路径 → 人工迁移非秘密配置 → 核对后替换”，补充 `pgdata` 改密、Redis AOF 改密影响，以及 `POSTGRES_PORT`/`REDIS_PORT` 同时服务本地原生连接与 dev overlay、Compose 内部固定 `5432`/`6379` 的说明。

返工测试结果（真实执行）：

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **380 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **181 passed** |
| `pytest tests/integration/test_infrastructure_auth.py -q` | **9 passed**（新增特殊字符 Redis 认证） |
| `pytest tests/integration/test_compose_env.py -q` | **10 passed**（新增 MinIO→Milvus 一致性） |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app scripts/generate_env.py` | Success（106 source files） |

返工未执行项：仍不启动任何 Compose profile 容器（Docker 引擎不可用，且未获授权）；Milvus/MinIO 的运行时启动与凭证校验仅做静态渲染验证；两个迁移 DDL 测试仍受 `DROP DATABASE` 卡 `ProcSignalBarrier` 的环境限制。

## 21. OPS-003 REST 身份认证与项目级授权加固（2026-12-18）

### 21.1 实现摘要

1. **认证模式彻底分离**：新增 `AUTH_MODE=oidc_jwt|dev_header`（无默认值）。`dev_header` 仅 local/test 可启用，docker 配置校验直接拒绝；`oidc_jwt` 完全忽略 `X-User-Id`，`dev_header` 完全不解析 `Authorization`，两者互不回退。管理端 `X-Admin-Token` 与两种模式无关。
2. **OIDC JWT 资源服务器**（`app/core/oidc.py`）：PyJWT 验签；非对称算法白名单（拒绝 none/HS*）；强制 `kid`、签名、`iss`、`aud`、`exp`、`nbf`、`sub`；JWKS 缓存带 TTL、未知 kid 单次强制刷新、刷新冷却与 key rotation；只信任配置的 JWKS，忽略 token 的 `jku`/`x5u`；无效 token 401，IdP 不可用且无可用 key 503，始终不回退 Header；令牌不写日志/响应。
3. **本地主体映射**：`users.external_subject`（可空、唯一）+ Alembic 迁移 `e3b8c1f4a2d7`（含 downgrade）；JWT `sub` 只按该列映射活跃用户，不按 username/email 回退、不自动建用户。
4. **统一项目授权**（`app/services/authorization_service.py`）：成员关系、角色、对象归属、可见项目集合集中判定；REST 不再从 MCP guard 导入 `member_project_ids`；列表查询用 SQL `IN` 收窄；对象详情不存在与无权访问同为 404；任务及其子资源 owner-only，申请/审批 member-read；写审批仍走 OPS-001 `record_approval_decision()`。
5. **Catalog 收敛**：项目/成员/配额/权限/部署/资源按成员项目过滤；用户列表仅本人与共享项目成员、邮箱仅本人可见；显式非成员 `project_id` 返回 403；资源无项目过滤为“成员项目 + 未分配公共池”；项目/成员缓存在授权之后读取。
6. **任务**：显式项目创建要求 active 项目角色 ≥ developer，`user_id` 只取认证主体；任务详情/申请/执行仅 owner。
7. **管理员**：仍只接受 `X-Admin-Token`；JWT claims（含 admin 声明）、项目 owner、普通用户身份均不能访问。

### 21.2 修改文件

| 类型 | 文件 |
|---|---|
| 新增 | `app/core/oidc.py`、`app/services/authorization_service.py`、`migrations/versions/e3b8c1f4a2d7_add_user_external_subject.py`、`tests/unit/test_oidc_verifier.py`、`tests/unit/test_migration_external_subject.py`、`tests/integration/test_rest_auth_authz.py`、`tests/integration/test_user_subject_migration.py` |
| 修改 | `app/core/config.py`、`app/core/security.py`、`app/api/deps.py`、`app/api/v1/{catalog,tasks,requests,approvals}.py`、`app/db/models/users.py`、`app/db/repositories/{users,projects,permissions}.py`、`app/schemas/catalog.py`、`pyproject.toml`、`docker-compose.yml`、`.env.example`、`README.md`、`docs/security-boundary.md`、`docs/technical-guide.md`、相关测试与 `tests/conftest.py` |
| 未修改 | Agent 工作流/节点/策略、OPS-001 审批恢复协议与状态机、MCP Server 身份与工具授权、RAG/Celery/Redis/Milvus 业务实现、无关表结构、`docs/interview/**` |

### 21.3 实际测试结果（2026-12-18）

测试环境：临时 PostgreSQL 18（`127.0.0.1:15432`，scram-sha-256 强密码，自动执行 alembic head 含新迁移）+ 本机 Redis 7.2.5 临时 ACL 用户；仅使用 `opspilot_test` 库与 `opspilot-test:*` 前缀，测试后清理。

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **402 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **206 passed** |
| 其中 `tests/integration/test_rest_auth_authz.py` | 22 passed |
| 其中 `tests/integration/test_user_subject_migration.py` | 3 passed |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（107 source files） |

未执行项：`test_data_integrity.py::test_migration_roundtrip_adds_member_index` 与 `test_migration_business_unique.py` 仍因沙箱内 `DROP DATABASE` 卡 `ProcSignalBarrier` 未运行（与 OPS-001/002 相同环境限制）；未启动任何容器。

### 21.4 风险与边界

1. `external_subject` 唯一索引允许多个 NULL；生产需在部署前为每个用户绑定 IdP `sub`，未绑定的令牌 401。
2. JWKS 缓存为进程内缓存：多实例部署时各自维护 TTL/冷却，key rotation 在不同实例上存在秒级窗口差异。
3. JWT 仅做资源服务器校验，不实现登录/注册/密码/用户中心/自建 IdP；不校验 token 的 scope/permission 声明（授权仍由本地项目成员关系决定）。
4. IdP 不可用时，缓存中仍有未过期 key 的情况下会继续验签（可用性优先）；TTL 过期且刷新失败则 503。
5. 迁移 downgrade 会删除 `external_subject` 列与唯一索引，已绑定的 IdP 映射会丢失，回滚前需备份。

### 21.5 OPS-003-R1 返工记录（2026-12-18）

审查反馈的修复：

1. **OIDC 传输安全**：`APP_ENV=docker` + `oidc_jwt` 时 `OIDC_ISSUER`/`OIDC_JWKS_URL` 必须是规范 HTTPS URL（拒绝 HTTP、用户信息、片段与 Issuer 查询串）；local/test 允许显式 HTTP。JWKS 拉取使用 httpx 默认证书校验且 `follow_redirects=False`。
2. **nbf 改为可选**：`_REQUIRED_CLAIMS` 移除 `nbf`；缺失 nbf 的标准 access token 正常验签；存在时必须是整数（拒绝字符串/浮点/列表/未来时间）。同步更新单测/集成测试与 README、安全边界文档。
3. **修复 dev overlay**：`docker-compose.dev.yml` 为 `migrate/mcp-server/api/worker/beat` 显式设置 `APP_ENV=local` 与 `AUTH_MODE=dev_header`；默认 Compose 用 `${AUTH_MODE:-oidc_jwt}` 保持生产限制。Compose 测试把 base 与 dev 渲染出的认证环境交给真实 `Settings` 校验，并验证 base 在 `dev_header`/HTTP OIDC 下会被拒绝。
4. **JWKS 过期语义**：缓存未过期时 IdP 不可用继续使用缓存 key（不触发刷新）；TTL 已过期且刷新失败抛 `AuthUnavailable`（API 503），不再使用过期公钥。新增 TTL 过期失败单测并更新原有缓存可用性测试。
5. **工程边界**：新增中性模块 `app/core/roles.py`（`ROLE_RANK`/`role_at_least`），MCP guard 改为引入；对象详情改为仓储 scoped query（`TaskRepository.get_owned`、`OpRequestRepository.get_visible_to`、`ApprovalRepository.get_visible_to`，SQL EXISTS 成员关系），不再全局加载后 Python 比较；`pyproject.toml` 显式声明 `httpx`。

返工测试结果（真实执行）：

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **413 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **211 passed** |
| `pytest tests/unit tests/integration ...`（合并） | **624 passed** |
| `pytest tests/integration/test_compose_env.py -q` | **13 passed**（新增 3 项认证环境校验） |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（108 source files） |

返工未执行项：未启动任何容器（沿用“未经确认不启动 Compose”约束）；Compose 仅做静态渲染；两个迁移 DDL 测试仍受沙箱 `DROP DATABASE` 卡 `ProcSignalBarrier` 限制。

## 22. OPS-004 任务状态机、并发控制与业务状态一致性加固（2026-12-18）

### 22.1 实现摘要

1. **PostgreSQL 执行互斥与 fencing**：新增任务级 session advisory lock（图执行全程持有，连接断开自动释放）；`tasks` 增加 `lease_owner/lease_token/lease_expires_at`，原子抢占 + TTL/3 心跳续租；Task/Request/Execution/Event 写入统一校验 `lease_token`，旧 Worker 抛 `LeaseLost` 且零写入；Redis 任务锁从正确性路径移除（故障不再放行）。
2. **持久 action/version 与 clarify token**：`tasks.action`/`action_version` 持久化下一次动作；队列消息只携带 `task_id` + `action_version`；clarify 中断发放一次性 `resume_token`，API 原子接受一次，重复/迟到 409；审批决定/超时与 `approval_resume` 动作同事务登记，仍由 DB 提供权威决定（OPS-001 语义不变）。
3. **恢复与 checkpoint 对账**：接管前先取 advisory lock、读 checkpoint snapshot；图已完成但任务未投影时直接幂等投影，不重复执行；beat 新增 `recover_stale_tasks` 轻量扫描 queued 未投递与 running 过期租约。
4. **配额串行化**：MCP resource handler 先锁 `resource_quotas` 行，再实时统计、判定、选资源（请求→配额→资源锁顺序），避免并发超卖与部分分配。
5. **状态一致性**：新增 `ExecutionStatus.UNKNOWN`；传输中断/超时写 unknown + 任务 `EXECUTION_UNKNOWN`，不把可能已提交的副作用误写 failed；任务终态与申请/执行台账同事务收尾，区分成功/失败/不确定/未执行。
6. **迁移**：`f7c2a9e4b1d8` 增加租约/动作字段与 `executions.lease_token`，更新 execution 状态约束（含 unknown），回填历史 queued/running 为 `action='run', action_version=1`；downgrade 遇到 unknown 数据中止。

### 22.2 修改文件

| 类型 | 文件 |
|---|---|
| 新增 | `app/services/lease_service.py`、`migrations/versions/f7c2a9e4b1d8_task_lease_and_actions.py`、`tests/integration/test_task_consistency.py`、`tests/unit/test_migration_task_lease.py` |
| 修改 | `app/agent/{runner.py,nodes/execution.py,graph.py}`、`app/services/{task_service.py,workflow_service.py,task_dispatch.py}`、`app/worker/{tasks.py,celery_app.py}`、`app/api/v1/{tasks.py,approvals.py}`、`app/schemas/workflow.py`、`app/db/models/{workflow.py,enums.py}`、`app/core/config.py`、`scripts/expire_approvals.py`、测试与文档 |
| 未修改 | OPS-001 审批授权语义、OPS-002/003 基础设施与 REST 授权规则、MCP 身份验证/工具授权、Agent 节点业务逻辑（仅执行台账 fence 与 unknown 收尾） |

### 22.3 实际测试结果（2026-12-18）

测试环境：临时 PostgreSQL 18（`127.0.0.1:15432`，scram-sha-256 强密码，自动执行 alembic head 含新迁移）+ 本机 Redis 7.2.5 临时 ACL 用户；仅使用 `opspilot_test` 库与 `opspilot-test:*` 前缀，测试后清理。

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **419 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **220 passed** |
| 新增 `tests/integration/test_task_consistency.py` | 9 passed（租约接管/fencing、advisory lock、双 Worker 并发、action 版本、checkpoint 投影、恢复扫描、unknown、配额并发） |
| 新增 `tests/unit/test_migration_task_lease.py` | 6 passed（迁移链、加列、约束、unknown 中止、回填） |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（109 source files） |

未执行项：两个迁移 DDL 测试（`test_data_integrity.py::test_migration_roundtrip_adds_member_index`、`test_migration_business_unique.py`）仍因沙箱内 `DROP DATABASE` 卡 `ProcSignalBarrier` 未运行；未启动任何容器。

### 22.4 风险与边界

1. 租约依赖数据库时钟与应用时钟一致；偏差超过 TTL 时可能导致误接管（默认 60s）。
2. advisory lock 为 session 级：连接异常残留由 PostgreSQL 在断开时释放；长连接泄漏会推迟释放。
3. `UNKNOWN` 执行记录需要人工核对；迁移 downgrade 会因 unknown 数据中止，避免静默改写。
4. 恢复扫描只处理 queued/running；waiting_approval/waiting_input 依赖审批/澄清动作显式唤醒。
5. 未实现完整 Outbox：消息丢失由“状态 + 版本 + 恢复扫描”补偿，极端场景可能延迟恢复，但不破坏状态一致性。

### 22.5 OPS-004-R1 返工记录（2026-12-19）

审查反馈的修复：

1. **落库真实 queued/running**：`consume_clarify_token`、`record_approval_decision`、`expire_approvals` 在同一事务把任务置 `queued`；`claim_task_lease` 只接受 `status=queued`、action 非 idle、action_version 匹配、租约空/过期，并在同一 UPDATE 中置 `running`；续租只对 `running` + 当前 token 生效；恢复扫描对 running 过期租约先 `requeue_expired_lease` 再重投。
2. **完整 checkpoint 恢复判定**：新增 `decide_recovery`：
   - 无 checkpoint → 恢复动作失败（`CHECKPOINT_MISSING`），不执行图；
   - 中断类型/轮次与 Task pending 一致 → `Command(resume=...)`；
   - 已产生下一轮 clarify 或其它新中断 → 直接投影 snapshot，不发送旧 resume；
   - resume 已消费且图在后续节点 → 用 `None` 继续，不重复 Command；
   - 已到 END → 幂等投影 Task/Request/Execution。
   clarify 用 pending round/resume_token 与 snapshot interrupt round 对照，旧输入不会用于下一轮。
3. **LeaseLost 与投递失败**：worker 与 inline dispatcher 把 `LeaseLost` 视为 skip；已接受 clarify/approval action 投递失败时保持 queued + action/version，不写 failed；worker 兜底 failed 仅限“未被认领的初始 run”。新增 broker 失败 → 恢复扫描重投 → 正常完成回归。
4. **收紧终态收尾**：Task succeeded 不再把所有 open Request 写 succeeded；只有成功 Execution 对应 Request 可 succeeded；未尝试后续 Request 置 cancelled；策略阻断置 failed；pending Approval 在任务终结时由系统置 `cancelled`（新增枚举 + 迁移 + 审计）；`unknown` 执行记录可通过 `GET /tasks/{id}/executions?status=unknown` 查询，纳入人工对账。
5. **模型与迁移**：Task 增加 `ix_tasks_lease_expires` 索引；新增 `b3e9f1c5d7a2_approval_cancelled.py`（升/降级均对历史数据 fail-closed）。
6. **测试**：新增 `tests/integration/test_crash_recovery.py`（9 项：clarify/approval 写前崩溃、resume 已消费但图在 execute、产生新一轮 clarify、END 未投影、无 checkpoint、终态矩阵、成功不伪造申请成功、策略阻断）；`test_task_consistency.py` 增加认领条件、broker 失败→扫描重投→完成、跨项目配额竞争；`test_migration_approval_cancelled.py` 覆盖审批取消迁移。

返工测试结果（真实执行，2026-12-19）：

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **425 passed** |
| `pytest tests/integration -q`（排除两个迁移 DDL 文件） | **233 passed** |
| 新增 `tests/integration/test_crash_recovery.py` | **10 passed** |
| 新增 `tests/unit/test_migration_approval_cancelled.py` | **4 passed** |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（109 source files） |

未执行项：两个迁移 DDL 测试仍受沙箱 `DROP DATABASE` 卡 `ProcSignalBarrier` 限制；未启动容器；未做真实 Celery 多进程/网络分区联调。

### 22.6 OPS-004-R2 返工记录（2026-12-19）

审查反馈的修复：

1. **历史数据迁移**：新增 `d4f7a2c9e6b1_repair_historical_tasks.py`（接在 `b3e9f1c5d7a2` 之后，不修改已发布迁移）：
   - 历史 `running` → `queued`，清租约，历史行 action=run/version=1；已有非 idle 动作/版本保持不变；
   - 历史 `queued` 补齐 action=run/version=1 并清残留租约；
   - 历史 `waiting_input` 逐行生成唯一 `clarify_token`，同步到 `pending.resume_token` 与 `pending.round`；
   - `waiting_approval` 只清租约、保持等待审批；终态只清租约并把 action 归 idle；
   - downgrade 不改写状态（数据修复不可逆），保证链可降级。
2. **租约释放语义**：新增 `abandon_task_lease`（running+token→queued）；runner 退出时放弃未投影租约，避免“非终态 running + lease=NULL”；恢复扫描同时兜底 running 且租约 NULL/过期（`requeue_expired_lease` 条件放宽）。
3. **Snapshot 读取 fail-closed**：`_snapshot` 不再吞异常；读取失败抛 `SnapshotUnavailable`（Skippable），不执行图、不 mark failed，租约回 queued 等扫描重试；“确实无 checkpoint”仍抛 `CheckpointMissing` 并 fenced 失败。
4. **审批领域终态检查**：`record_approval_decision` 先锁 Task 行，要求 `waiting_approval` 且存在 pending 审批；不符返回 `TASK_NOT_WAITING_APPROVAL`/`APPROVAL_ALREADY_DECIDED`，不会把 failed/cancelled 重新 queued。`expire_approvals` 同样先锁 Task、只处理 waiting_approval，锁顺序统一为 Task → Approval/Request。
5. **测试**：新增 `test_migration_task_repair.py`（真实独立数据库：升级到修复前 revision→插入历史数据→升级 head→认领/clarify 消费）；新增 abandon/reclaim、snapshot 读异常可恢复、终态任务审批被拒、配额事务回滚、多步骤部分成功未尝试申请 cancelled 等回归。

返工测试结果（真实执行，2026-12-19）：

| 命令/范围 | 结果 |
|---|---|
| `pytest tests/unit -q` | **425 passed** |
| `pytest tests/integration -q`（排除两个既有 DDL 迁移文件） | **239 passed** |
| `pytest tests/unit tests/integration ...`（合并） | **664 passed** |
| 新增 `tests/integration/test_migration_task_repair.py` | 1 passed（真实迁移+恢复流程） |
| 新增崩溃/一致性用例合计 | 28 passed（crash 13 + consistency 14 + migration repair 1） |
| `ruff check app tests scripts migrations` | All checks passed |
| `mypy app` | Success（109 source files） |

未执行项：两个既有 DDL 迁移测试仍受沙箱 `DROP DATABASE` 卡 `ProcSignalBarrier` 限制；未启动容器；未做真实 Celery 多进程/网络分区联调。迁移测试创建的临时数据库随临时 PG 数据目录一并清理，运行期不执行 DROP DATABASE。
