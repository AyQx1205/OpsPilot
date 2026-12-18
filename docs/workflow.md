# LangGraph 工作流与状态设计

> 版本 v1.0（设计稿，待确认）。LangGraph StateGraph + AsyncPostgresSaver + 动态 `interrupt`。

## 1. 图总览

```
                    START
                      │
                  ┌───▼────┐
                  │prepare │  载入任务、幂等校验、写 task_events
                  └───┬────┘
                  ┌───▼──────┐
                  │understand│  LangChain 结构化输出：意图 + 申请草稿
                  └───┬──────┘
                  ┌───▼────┐
             ┌────│validate│────┐ 纯代码：schema 校验 + 缺失字段
             │    └───┬────┘    │
      missing│        │ok       │missing & rounds>=2
        ┌────▼───┐    │         │
        │clarify │    │         │
        └────┬───┘    │         │
             └────────┤         │
                      │         │
                 ┌────▼─────┐   │
                 │ retrieve │   │ RAG：BM25+Milvus 混合检索
                 └────┬─────┘   │
                 ┌────▼─────┐   │
                 │  gather  │   │ MCP 只读：并行查询
                 └────┬─────┘   │
                 ┌────▼─────┐   │
                 │  decide  │   │ 策略引擎（确定性，唯一裁决点）
                 └────┬─────┘   │
          ┌───────────┼─────────┐
      deny│      allow│  need   │need_approval
          │           │         │
          │      ┌────▼─────┐ ┌─▼────────┐
          │      │ request  │ │ request  │ 创建申请单(+审批单)
          │      └────┬─────┘ └─┬────────┘
          │           │         │
          │           │    ┌────▼─────┐
          │           │    │ approve  │ interrupt 等待人工
          │           │    └────┬─────┘
          │           │         │approved
          │      ┌────▼─────────▼──┐   rejected/timeout
          │      │     execute     │──────────┐
          │      └────┬────────────┘          │
          │           │ok                     │
          │      ┌────▼─────┐                 │
          │      │  verify  │                 │
          │      └────┬─────┘                 │
          └───────────┴───────────┬───────────┘
                         ┌────────▼────────┐
                         │    finalize     │
                         └────────┬────────┘
                                 END
```

`graph.compile(checkpointer=saver)`；调用时 `config={"configurable": {"thread_id": str(task.id)}, "recursion_limit": 25}`。

## 2. State 定义

```python
# app/agent/state.py
from typing import Annotated, Any, Literal, TypedDict
import operator

Intent = Literal["resource_request", "permission_request", "deploy_request",
                 "mixed_request", "query", "unknown"]
Decision = Literal["allow", "need_approval", "deny"]
RiskLevel = Literal[0, 1, 2, 3]

class RequestDraft(TypedDict):
    type: Literal["resource", "permission", "deploy"]
    payload: dict[str, Any]
    depends_on_index: int | None

class PolicyResult(TypedDict):
    decision: Decision
    risk_level: RiskLevel
    violations: list[dict[str, Any]]      # {rule, code, message, fatal}
    required_approvals: int
    cited_chunks: list[str]               # 命中的知识条款 id

class StepResult(TypedDict):
    step_no: int
    tool: str
    ok: bool
    idempotency_key: str
    data: dict[str, Any] | None
    error: dict[str, Any] | None

class OpsState(TypedDict, total=False):
    # 身份与任务
    task_id: str
    user_id: int
    project_id: int | None
    raw_input: str
    # 理解结果
    intent: Intent
    drafts: list[RequestDraft]
    slots: dict[str, Any]
    missing_fields: list[str]
    clarify_rounds: int
    # 上下文
    knowledge: list[dict[str, Any]]       # 截断：{chunk_id,title,clause,text,scores}
    tool_context: dict[str, Any]          # 只读查询摘要：配额/资源/成员/权限/部署
    # 判定与申请
    policy: PolicyResult
    request_ids: list[int]
    request_nos: list[str]
    approval_ids: list[int]
    # 审批与执行
    approval: dict[str, Any]             # {status, approver_id, comment, decided_at}
    execution_plan: list[dict[str, Any]] # {step_no, tool, args, depends_on}
    step_results: Annotated[list[StepResult], operator.add]
    attempt: int
    # 收尾
    status: str
    final_answer: str
    errors: Annotated[list[dict[str, Any]], operator.add]
```

设计约束：
1. `step_results` 与 `errors` 用 `operator.add` 累加，便于回放；其余字段覆盖写。
2. 不存大对象：`knowledge` 每条正文截断 500 字，`tool_context` 只存摘要字段。
3. State 中不存 SQLAlchemy/ORM 对象，全部可 JSON 序列化（checkpointer 要求）。

## 3. 节点职责

| # | 节点 | 输入 | 输出 | 失败处理 |
|---|---|---|---|---|
| 1 | `prepare` | task_id | 回填 project_id/slots 初值；写 `node_enter` 事件；校验任务非终态 | 任务不存在/已终态 → 直接 finalize(failed) |
| 2 | `understand` | raw_input + 历史澄清 | intent、drafts、slots | 结构化输出失败重试 1 次；再失败降级 `RuleBasedLLM`；仍失败 → finalize(failed, INTENT_UNRESOLVED) |
| 3 | `validate` | drafts | missing_fields（纯 Pydantic + 业务必填表） | 不抛异常，输出缺失列表 |
| 4 | `clarify` | missing_fields | `interrupt({"type":"clarify", ...})` → 用户补充值 → 合并 slots | 轮次上限 2；超限 finalize(failed, CLARIFY_EXHAUSTED) |
| 5 | `retrieve` | intent + 原始文本 | knowledge top5 | Milvus 不可用 → 降级纯 BM25，记 warning 事件，不失败 |
| 6 | `gather` | drafts + project_id | tool_context（`asyncio.gather` 并行 MCP 只读调用） | 单个查询失败 → 标记 `degraded=true`；关键查询（配额/成员）失败 → finalize(failed) |
| 7 | `decide` | drafts + tool_context + knowledge | policy（decision/risk/violations/cited_chunks）。取项目事实与重复申请后调用 `app/services/policy_engine.py` | 规则内部异常 → deny（fail-closed，`POLICY_ENGINE_ERROR`） |
| 8 | `request` | drafts + policy | request_ids、request_nos、approval_ids。写 `op_requests`/`approvals`/`audit_logs` | 同任务同内容复用已有单据（幂等）；DB 失败 → 整体回滚 |
| 9 | `approve` | approval_ids | `interrupt({"type":"approval", ...})` → 恢复后**只读**数据库中的审批结果（`get_task_approval_resolution`） | 决定未落库/状态不一致 → 不执行、恢复信号被安全跳过（`APPROVAL_NOT_RESOLVED`）；超时由脚本/beat 置 expired 后发唤醒信号 |
| 10 | `execute` | execution_plan + approval | step_results（逐工具执行、幂等、最多重试 1 次） | 单步失败即停止；失败步写 `executions.status=failed` |
| 11 | `verify` | step_results | MCP 回读校验（query_resource / check_permission / query_deployment） | 回读失败 → `verified=False`，不回滚已执行操作 |
| 12 | `finalize` | 全部 | tasks.status/result、审计、Langfuse 收尾、final_answer | 自身失败只记日志，不回滚已执行操作 |

单节点代码量控制在 80 行内；业务查询与写入全部下沉到 `app/services` 与 `app/db/repositories`，节点只做编排与状态读写。

## 4. 条件边

```python
# app/agent/graph.py 摘要
g.add_edge(START, "prepare")
g.add_edge("prepare", "understand")
g.add_edge("understand", "validate")

g.add_conditional_edges("validate", route_after_validate, {
    "clarify": "clarify",
    "retrieve": "retrieve",
    "finalize": "finalize",
})
g.add_edge("clarify", "validate")        # 补充后重新校验

g.add_edge("retrieve", "gather")
g.add_edge("gather", "decide")

g.add_conditional_edges("decide", route_after_decide, {
    "request_auto": "request",           # allow：不需要审批
    "request_approval": "request",       # need_approval
    "finalize": "finalize",              # deny
})
g.add_conditional_edges("request", route_after_request, {
    "approve": "approve",
    "execute": "execute",
    "finalize": "finalize",
})
g.add_conditional_edges("approve", route_after_approve, {
    "execute": "execute",
    "finalize": "finalize",              # rejected / timeout
})
g.add_conditional_edges("execute", route_after_execute, {
    "verify": "verify",
    "finalize": "finalize",
})
g.add_edge("verify", "finalize")
g.add_edge("finalize", END)
```

`route_after_validate`：`missing and clarify_rounds < 2` → clarify；`missing` → finalize；否则 retrieve。
`route_after_decide`：`deny` → finalize；`allow` → request_auto；`need_approval` → request_approval。存在多个 draft 时，只要有一条 deny 即整体 deny；只要有一条 need_approval 即整体走审批。
`route_after_execute`：所有 step `ok` → verify；存在 `fatal` 失败 → finalize。

节点级重试（框架能力）仅用于 `retrieve`/`gather` 这类幂等只读节点：`add_node(..., retry_policy=RetryPolicy(max_attempts=3, initial_interval=1.0))`。`execute` 不用框架重试，自己控制，因为需要写 `executions` 台账。

## 5. Human-in-the-loop

### 5.1 双中断点
| 中断类型 | 触发节点 | payload | 恢复入口 |
|---|---|---|---|
| `clarify` | `clarify` | `{type, missing_fields, question, current_slots}` | `POST /tasks/{id}/clarify` → `Command(resume={"values": {...}})` |
| `approval` | `approve` | `{type, request_nos, approval_ids, risk_level, violations, expires_at}` | `POST /approvals/{id}/approve\|reject` → 决定先经领域命令落库 → `Command(resume={"approval_resume": true})`（固定唤醒信号，不含决定） |

任务状态映射：clarify → `waiting_input`；approval → `waiting_approval`；其余运行中 → `running`。

### 5.2 四条必须遵守的规则
1. **`interrupt()` 之前的代码在恢复时会重跑**。因此 `approve` 节点必须是"无副作用 + 可重入"：审批单在 `request` 节点已创建，`approve` 中断前只读。
2. **未审批绝不执行**：`execute` 入口调用 `assert_executable()`，要求策略非 deny、该任务所有申请单处于 `approved`、需要审批时审批单全部 `approved`；否则 finalize(failed, `APPROVAL_REQUIRED` / `REQUEST_NOT_APPROVED`) 并写审计。
3. **恢复后再校验策略**：`execute` 前重跑 `policy_engine.evaluate()`，若从 approved 变为 deny（例如期间配额被占满），中止执行。
4. **审批决定只能由领域命令写入，队列只负责唤醒**：唯一的人类审批写入口是 `workflow_service.record_approval_decision`（授权、自审批限制、pending/过期校验、整单迁移、审计都在同一事务内完成）；`approve` 节点恢复后只调用 `get_task_approval_resolution` 读取数据库中的权威结果，不再写审批单。Celery / BackgroundTasks / `scripts/expire_approvals.py --resume` 只投递 `{"approval_resume": true}`；旧格式 `{"decision": "...", "approver_id": ...}` 一律拒绝（`RESUME_DECISION_NOT_ACCEPTED`），不保留兼容旁路。

### 5.3 超时
阶段六由 `scripts/expire_approvals.py --resume` 触发（阶段七改由 Celery beat 每 5 分钟执行）：
1. 查 `approvals where status='pending' and expires_at < now()`；
2. 置 `status='expired'`、对应 `op_requests.status='expired'`；
3. 写 `audit_logs(action='approval.expired')`；
4. 发送 `{"approval_resume": true}` 唤醒工作流，任务读取数据库中已落库的 `expired` 审批结果后收尾为 failed(`APPROVAL_TIMEOUT`)。

超时是**唯一**不经过人工命令的状态迁移路径（`expire_approvals`，系统身份写审计）；恢复时审批人一律取自数据库，系统超时为 `NULL`，不伪造用户 ID。超时后可重新发起需求，旧申请单不再复用。

## 6. 幂等与防重复执行

执行计划在执行前落库到 `executions`（status=running），工具调用成功后更新为 succeeded 并写响应。

阶段六实现（`app/services/workflow_service.py::claim_step`）：

```
key = f"{task_id}:{step_no}:{tool}:{sha256(canonical(args))[:12]}"   # app/core/ids.py
execute:
  1. assert_executable()                    # 策略非 deny + 申请单/审批单 approved
  2. for step in plan:
       with tx: pg_advisory_xact_lock(hashtext(key)); 已有 succeeded → 直接复用
       data = await mcp.call_tool(step.tool, args)   # args 内嵌同一个 idempotency_key
       with tx: 更新 executions=succeeded + 申请单=succeeded
```

三道防线：① `executions.idempotency_key` 唯一索引（DB 兜底）② 执行前查台账跳过已成功步骤 ③ `pg_advisory_xact_lock` 串行化同键并发（Redis 分布式锁在阶段七补上，用于任务级互斥）。MCP 写工具用同一个 `idempotency_key` 做重放保护，因此"台账写失败但工具已生效"的重试不会产生二次副作用。此外 `POST /tasks` 用 `client_request_id` 去重，`POST /approvals/{id}/approve` 用 `SELECT ... FOR UPDATE` + 状态机校验，重复点击返回 409 且不改状态。

## 7. 重试策略

| 对象 | 策略 |
|---|---|
| LLM 结构化输出 | 解析失败重试 1 次（附错误信息重问），再失败降级规则实现 |
| MCP 只读调用 | 超时/连接错误最多 3 次，指数退避 1s/2s/4s |
| MCP 写调用 | 只在"确定未生效"的错误（连接超时前未发送、工具返回 `RETRYABLE=true`）时重试；业务错误不重试 |
| 图节点 | 只读节点用 `RetryPolicy`；写节点由 `execute` 内部管理 |
| 整体任务 | 不做整图重跑（避免重复副作用）；失败由用户重新提交 |

## 8. 与 Celery 的协作（阶段七已实现）

```python
# app/worker/tasks.py
@celery_app.task(bind=True, name="app.worker.tasks.run_workflow", acks_late=True, max_retries=0)
def run_workflow(self, task_id: str, resume_value: dict | None = None) -> dict:
    settings = _settings()                     # get_settings() + configure_logging
    result = asyncio.run(run_task(task_id, resume_value, settings=settings))
    return {"task_id": task_id, "status": result.get("status"), ...}
```

要点：
- 一个任务一个 `asyncio.run`（`run_task` 内部自带 checkpointer、数据库连接池与 MCP 客户端生命周期），避免跨任务复用连接池导致 `attached to a different loop`。
- worker 配置 `--pool=solo`（Windows 无 fork）、`worker_prefetch_multiplier=1`、`task_acks_late=true`；重复投递由 `tasks.status` 状态机 + `executions.idempotency_key` + MCP 幂等键拦住，**不会产生重复副作用**。
- `interrupt` 不是异常，图正常返回，`result["__interrupt__"]` 存在时 `apply_graph_result` 把任务置 `waiting_input`/`waiting_approval`。
- 触发点收口在 `app/services/task_dispatch.py`：`TASK_TRIGGER=inline` 走 `BackgroundTasks`（测试/单机），`=celery` 走 `run_workflow.delay`；broker 不可用时返回 503 `BROKER_UNAVAILABLE`，不会静默丢任务。
- beat 每 `APPROVAL_SCAN_SECONDS`（默认 300s）执行 `app.worker.tasks.expire_approvals`：置 expired → 写审计 → 投递 `run_workflow(task_id, {"approval_resume": true})`（只唤醒，不携带决定）。
- 失效投递（任务已终态、不是对应等待状态、信号格式非法、审批未落库/不一致、任务被其他执行者锁定）只记录结构化告警并正常确认消息，任务保持 `waiting_*`，不会被打成 `failed`；其余异常仍走 `mark_task_failed`。
- Redis 的三个真实职责：`idem:client_request:*`（提交幂等快路径，DB 唯一约束兜底）、`lock:task:*`（任务级互斥，Redis 故障时降级放行）、`cache:project|members:*`（只读缓存，seed/reset 时失效）。

## 9. LLM 抽象与可测性

```python
class LLMClient(Protocol):
    async def structured(self, *, system: str, user: str,
                         schema: type[BaseModel], temperature: float = 0.0) -> BaseModel: ...
    async def text(self, *, system: str, user: str) -> str: ...
```

- `OpenAICompatClient`：`ChatOpenAI` + `with_structured_output(schema, method="function_calling")`，兼容 OpenAI/DeepSeek/通义等兼容端点。
- `RuleBasedLLM`：正则 + 关键词表，覆盖三条业务的常见表达（"4核8G"、"项目 A"、"v1.4.2"、"开通…权限"、"部署…到 staging"），输出与 `OpenAICompatClient` 相同的 Pydantic 模型。
- 选择：`LLM_MODE=openai|rule`。pytest 与 20 个评测场景默认 `rule`，结果确定可复现；`openai` 只跑 smoke。
- 检索同理：`EMBEDDING_MODE=openai|hash`，`hash` 为确定性伪向量，仅用于测试向量通路。

## 10. 可观测性埋点

| 位置 | 埋点 |
|---|---|
| 任务入口 | `request_id`/`task_id` 注入日志上下文；Langfuse trace 命名 `task:{task_id}` |
| 每个节点 | `task_events(node_enter/node_exit, {duration_ms})`；Langfuse span（`@observe`） |
| LLM 调用 | LangChain `CallbackHandler` 自动记录 prompt/输出/token |
| 检索 | span attributes：`bm25_hits`、`vector_hits`、`top_score`、`cited_ids` |
| MCP 调用 | `task_events(tool_call/tool_result)` + span：工具名、耗时、错误码 |
| 策略判定 | `policy_report` 落 `op_requests`，同时写 span attributes（decision/risk） |
| 失败 | `errors` 累加 + 审计 + 日志 error 级（含 code，不含密钥） |

## 11. 待确认项

1. 澄清是否要做成 `interrupt`（本项目采用）还是"直接返回缺参提示、由用户新建任务"（更简单，但演示效果弱）。
2. 复核策略：prod 部署是否强制 `rollback_version`（当前设计：强制，违反即 deny）。
3. 是否接受"评测用规则 LLM"这一口径（保证 20 个场景可复现）。

## 12. 阶段六实现记录（2026-12-12）

### 12.1 六条规则与 main.md 检查项的对应

`app/services/policy_engine.py` 是唯一裁决点，纯函数、不访问数据库：

| 规则 | 覆盖的 main.md 检查项 | 关键失败码 |
|---|---|---|
| `project_scope` | 项目归属、角色边界、项目环境一致性 | `PROJECT_NOT_FOUND`、`NOT_PROJECT_MEMBER`、`ROLE_NOT_ALLOWED`、`PROJECT_ENV_MISMATCH`、`PROD_RESOURCE_NEEDS_REVIEW`、`INVALID_PAYLOAD` |
| `quota` | 资源配额 | `QUOTA_EXCEEDED`、`COUNT_EXCEEDS_LIMIT`、`EVIDENCE_MISSING` |
| `permission` | 用户权限（目标成员、越级、高危码到期） | `ESCALATION_FORBIDDEN`、`TARGET_NOT_MEMBER`、`HIGH_RISK_EXPIRY_MISSING`(warn) |
| `deploy_feasibility` | 版本可部署性、prod 回滚（DC-001） | `DEPLOYMENT_NOT_FOUND`、`VERSION_NOT_BUILDABLE`、`ROLLBACK_REQUIRED`、`ROLLBACK_NOT_AVAILABLE` |
| `deploy_window` | 部署时间窗口、每月最后工作日冻结 | `OUT_OF_CHANGE_WINDOW`、`CHANGE_FREEZE` |
| `duplicate` | 重复申请（同项目+同类型+同 payload_hash，24h 窗口） | `DUPLICATE_REQUEST` |

"风险等级判断/审批要求判断"作为输出层：风险 1（普通授权）/2（资源、staging 变更、高危授权）/3（prod 变更，审批人需 owner）；三类业务规范都要求人工审批，因此 `decision` 实际只会是 `deny` 或 `need_approval`（`allow` 分支保留但当前不可达）。

### 12.2 新增接口（main.md §4.1）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/tasks` | 提交需求（202），`BackgroundTasks` 触发工作流，`client_request_id` 去重 |
| GET | `/api/v1/tasks/{id}` | 任务状态 + `pending`（澄清/审批载荷） |
| POST | `/api/v1/tasks/{id}/clarify` | 补充参数并恢复（`Command(resume={"values": ...})`） |
| GET | `/api/v1/tasks/{id}/requests`、`/executions` | 申请单与执行台账 |
| GET | `/api/v1/requests`、`/requests/{id}` | 申请记录（仅本人参与的项目可见） |
| GET | `/api/v1/approvals`、`/approvals/{id}` | 审批记录 |
| POST | `/api/v1/approvals/{id}/approve`、`/reject` | 审批决策；重复处理 409、无权限 403 |

### 12.3 实现层面的偏差

1. **审批粒度=整单**：一个任务产生的所有审批单同进同退，对任一条决策即整单生效（不支持部分通过）。
2. **授权只能由 owner 发起**：沿用阶段五 `guard` 的能力模型（`maintainer` 不具备 `perm.grant`），因此权限申请演示用 owner；`maintainer` 申请会被 `ROLE_NOT_ALLOWED`/`ESCALATION_FORBIDDEN` 拒绝。
3. **目标角色偏低只提示**：规范只禁止"越级授予"，不禁止给低角色追加权限码，故 `TARGET_ROLE_TOO_LOW` 为非致命提示。
4. **并发锁用 Postgres advisory lock**，Redis 分布式锁留到阶段七（阶段七还要引入 Redis 幂等键与缓存）。
5. **Windows 事件循环兜底**：uvicorn 自建 Proactor 循环时，`app/core/compat.py::run_with_compatible_loop` 把工作流放到独立 Selector 循环执行，否则 psycopg 异步 checkpointer 直接报 `InterfaceError`。
