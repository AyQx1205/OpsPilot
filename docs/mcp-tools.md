# MCP 工具服务设计

> 版本 v1.0（设计稿，待确认）。官方 `mcp` Python SDK，FastMCP + streamable-http 传输。

## 1. 部署形态

| 项 | 值 |
|---|---|
| 实现 | `app/mcp/server/app.py`：`FastMCP(name="opspilot-ops")` |
| 传输 | 生产/演示：`streamable-http`（`0.0.0.0:8001`，路径 `/mcp`）；单测：内存会话 `create_connected_server_and_client_session` |
| 客户端 | `app/mcp/client/manager.py`：复用 `streamablehttp_client` 会话，超时 10s，只读调用重试 3 次 |
| 鉴权 | 传输层 `Authorization: Bearer ${MCP_SERVICE_TOKEN}`；业务层 `actor` 入参二次校验 |
| 返回 | 统一 JSON（优先 `structuredContent`，同时写入 `TextContent` 便于调试） |
| 审计 | 所有写工具在 `guard` 中写 `audit_logs`，actor_type=agent（附带真实 user_id） |

### 1.1 鉴权模型（明确局限）
MCP 协议本身不定义终端用户身份传播机制。因此：
1. 传输层只保证"调用方是 OpsPilot 主应用"（service token）。
2. 每个工具强制要求 `actor`（用户 id），服务端独立查询 `project_members` 校验"该用户是否有权对该项目做此事"。
3. 服务端**不信任**主应用传来的 project_id 与 actor 关系，一律重新查库校验（防越权，见 `guard.require_member`）。
这一限制会写入 README，作为"生产环境应换成 OAuth2 + per-user token"的已知取舍。

## 2. 统一返回结构

```json
{
  "ok": true,
  "data": { },
  "error": null,
  "meta": {"tool": "check_quota", "duration_ms": 12, "idempotency_key": null}
}
```

失败：
```json
{
  "ok": false,
  "data": null,
  "error": {"code": "QUOTA_EXCEEDED", "message": "项目 proj-a 内存配额不足", "retryable": false, "details": {"limit_gb": 32, "used_gb": 28, "requested_gb": 8}},
  "meta": {"tool": "check_quota", "duration_ms": 9}
}
```

统一 `guard` 装饰器负责：Pydantic 入参校验（非法 → `INVALID_ARGUMENT`）→ 用户身份令牌验签（缺失/伪造 → `UNAUTHORIZED`，过期 → `TOKEN_EXPIRED`）→ `actor` 与令牌 `sub` 一致性校验 → actor 存在性/项目成员校验（→ `PERMISSION_DENIED`）→ 写工具的"已审批申请单"独立复核（类型/项目/申请人/任务归属/`approvals` 状态）→ 幂等（写工具）→ 审计 → 异常包装（未预期异常 → `INTERNAL_ERROR`，不泄露堆栈）。`actor_token` 永不进入重放指纹、审计明细或日志。

### 2.1 身份认证（服务身份 + 用户身份）

| 身份 | 凭证 | 校验位置 | 作用 |
|---|---|---|---|
| 服务身份 | `Authorization: Bearer <MCP_SERVICE_TOKEN>` | HTTP 中间件 | 只证明调用方是 OpsPilot 主应用/Worker |
| 用户身份 | 工具入参 `actor_token` | `guard.execute` | 证明具体用户，`sub` 是唯一可信 actor |

- 令牌由主应用使用 `MCP_USER_TOKEN_SECRET` 以 HMAC-SHA256 签发，格式 `v1.<payload>.<signature>`。
- claims：`sub`（用户 ID）、`tool`（工具名）、`iat`、`exp`、`jti`、`iss=opspilot-api`、`aud=opspilot-mcp`。
- 默认有效期 5 分钟；签名使用恒定时间比较；校验 `iat/exp/aud/iss/tool`。
- `jti` 用于追踪与未来拒绝名单，**不做一次性防重放**：MCP 客户端存在连接重试、Agent 存在幂等重试，一次性 nonce 会误伤正常重试；写操作重复执行由幂等键与申请单消费约束。
- 所有工具（读与写）都必须携带 `actor_token`；缺失时由服务端入参校验直接拒绝。
- 当前 HMAC 方案属于开发态内部身份传递；共享密钥信任边界、`X-User-Id` 开发态限制、生产必须接入 JWT/OIDC、非对称签名与 TLS 等要求见 [security-boundary.md](security-boundary.md)。

## 3. 工具清单

以下所有工具均要求公共入参 `actor: int`（声明值）与 `actor_token: str`（必填短时用户令牌）；表格中不再重复列出。服务端以验签后的 `sub` 为准，并要求 `actor == sub`。

调用示例（主应用侧，`MCPToolClient` 自动按绑定用户注入 `actor` 与 `actor_token`）：

```python
from app.mcp.client.manager import MCPToolClient

client = MCPToolClient(
    url="http://127.0.0.1:8001/mcp",
    token=settings.mcp_service_token,
    user_id=1,
    user_token_secret=settings.mcp_user_token_secret,
    user_token_ttl_seconds=settings.mcp_user_token_ttl_seconds,
)
data = await client.call_tool(
    "query_resource", {"actor": 1, "resource_type": "vm"}
)
```

手工构造工具入参时必须包含令牌；令牌由主应用签发，不能由调用方自行拼造：

```python
from app.mcp.auth import mint_user_token

token = mint_user_token(
    1, tool="query_resource", secret=settings.mcp_user_token_secret
)
arguments = {"actor": 1, "resource_type": "vm", "actor_token": token}
```

### 3.1 资源管理

#### `query_resource`
只读。查询资源实例。
| 入参 | 类型 | 必填 | 说明 |
|---|---|---|---|
| actor | int | 是 | 调用用户 |
| project_id | int \| null | 否 | 为空则查全局可用资源 |
| resource_type | `vm`\|`db`\|`k8s_ns` \| null | 否 | |
| status | `available`\|`allocated`\|... \| null | 否 | |
| min_cpu / min_memory_gb | number \| null | 否 | 规格下限过滤 |
| limit | int (1-50) | 否 | 默认 20 |

出参 `data`：`{"items": [{id, code, project_id, type, spec, status}], "total": n}`。
权限：actor 为项目成员（指定 project_id 时）或任意启用用户（全局查询）。
幂等：N/A。

#### `check_quota`
只读。返回项目配额、已用量、余量，并给出"能否满足请求"的确定性结论。
| 入参 | 类型 | 必填 |
|---|---|---|
| actor | int | 是 |
| project_id | int | 是 |
| resource_type | `vm`\|`db`\|`k8s_ns` | 是 |
| requested_cpu / requested_memory_gb / requested_count | number | 否 |

出参 `data`：`{limit:{cpu,memory_gb,max_count}, used:{cpu,memory_gb,count}, remaining:{...}, fits: bool}`。
权限：项目成员。幂等：N/A。

#### `create_resource_request`
**写操作**。执行一张**已审批通过**的资源申请单（模拟：从 available 池中取匹配资源并置 allocated + 绑定项目）。
| 入参 | 类型 | 必填 | 说明 |
|---|---|---|---|
| actor | int | 是 | |
| request_id | int | 是 | 已审批的资源申请单 ID |
| project_id | int | 是 | 必须与申请单项目一致 |
| resource_type | str | 是 | 必须与申请单 payload 一致 |
| cpu / memory_gb / disk_gb | number | 是 | 必须与申请单 payload 一致 |
| count | int (1-5) | 是 | 必须与申请单 payload 一致 |
| env | `staging`\|`prod` | 是 | 必须与申请单 payload 一致；prod 需更高权限 |
| zone | str \| null | 否 | 必须与申请单 payload 一致；格式 `stg-N` / `prd-N`，且必须与 env 同空间（staging→`stg-`、prod→`prd-`），否则返回 `ZONE_ENV_MISMATCH`。非空时只从该 zone 取资源，绝不回退到其他 zone；为空时按 env 的 `stg/prd` 前缀选择 |
| idempotency_key | str | 是 | `{task_id}:{step}:{tool}:{hash}` |

出参 `data`：`{request_id, resource_ids:[...], codes:["vm-stg-0007"], project_id}`。
权限：actor 为 owner/maintainer/developer；`env=prod` 仅 owner/maintainer。
审批门禁：申请单类型必须为 `resource`、状态 `approved`、`approvals` 全部 `approved`，且 `applicant_id` 与任务 `user_id` 都等于 actor；执行成功后在同事务内置为 `succeeded`。
完整绑定：工具用上述全量业务字段重建规范 payload，与 `op_requests.payload` 做**字典相等比较**（包含 `zone` 的显式 None）；缺字段、多字段或任一字段不同都返回 `REQUEST_PAYLOAD_MISMATCH`，不产生资源分配。
幂等：同 key 直接返回首次结果（`audit_logs` 台账）；同一申请单换 key 再次执行会被拒绝。
错误：`REQUEST_NOT_APPROVED`、`REQUEST_PAYLOAD_MISMATCH`、`ZONE_ENV_MISMATCH`、`NO_RESOURCE_AVAILABLE`、`QUOTA_EXCEEDED`、`PROJECT_ENV_MISMATCH`。

### 3.2 权限管理

#### `query_project_members`
只读。| 入参：`actor`, `project_id`, `role?`。出参：`{items:[{user_id, username, role, joined_at}], total}`。权限：项目成员。

#### `check_permission`
只读。| 入参：`actor`, `project_id`, `user_id`, `permission_codes[]`。
出参：`{user_id, grants:[{code, granted: bool, expires_at, source}], all_granted: bool}`。
权限：项目成员。用于策略引擎的"是否已有权限/避免重复授予"判定。

#### `grant_permission`
**写操作**。执行一张**已审批通过**的权限申请单。
| 入参 | 类型 | 必填 | 说明 |
|---|---|---|---|
| actor / request_id / project_id / user_id / codes / idempotency_key | | 是 | `request_id` 为已审批的权限申请单 |
| expires_at | datetime \| null | 否 | 必须与申请单 payload 一致 |

行为：校验 actor 具备 `perm.grant` 权限且目标用户是项目成员 → 复核申请单类型/项目/申请人/任务归属/`approvals` → 用 `user_id` 反查用户名，重建 `{target_user, codes(排序去重), expires_at(或 None)}` 的完整规范 payload 与审批内容做字典相等比较 → 按目标加事务级 advisory lock 后 upsert `permissions`（活跃唯一约束，重复授予视为幂等成功）。
权限申请 payload 的 `codes` 在入库前统一执行 strip、去重、排序；同一权限集合的不同顺序或重复项会得到相同业务指纹。
出参：`{request_id, user_id, granted:[{code, expires_at, status}], skipped:[...]}`。
权限：`perm.grant`（仅 owner）；**不可授予高于自身的权限码**（角色级别比较）。
审批门禁：申请单状态 `approved` 且 `approvals` 全部 `approved`；执行成功置 `succeeded`。
错误：`REQUEST_NOT_APPROVED`、`REQUEST_PAYLOAD_MISMATCH`、`PERMISSION_DENIED`、`INVALID_TARGET_USER`、`ESCALATION_FORBIDDEN`。

### 3.3 部署管理

#### `query_deployment`
只读。| 入参：`actor`, `project_id`, `service_name?`, `env?`。
出参：`{items:[{id, service_name, env, current_version, available_versions, status, last_deployed_at}]}`。
权限：项目成员。

#### `create_change_request`
**写操作**。登记变更单（模拟：写一份变更记录并返回 change_id），不触发部署。
| 入参 | 类型 | 必填 |
|---|---|---|
| actor / project_id / service_name / env / version | | 是 |
| task_id | str(UUID) | 是（变更单必须挂在一次任务下，`op_requests.task_id` 非空） |
| rollback_version | str \| null | 否（prod 必填） |
| reason | str (≤500) | 是 |
| idempotency_key | str | 是 |

出参：
- 新建：`{change_id, request_no, status:"registered", risk_hint, task_id, task_status, deduplicated:false}`
- 重复：`{change_id:<已有ID>, request_no:<已有单号>, status:<已有状态>, risk_hint:<已有风险>, task_id, task_status, deduplicated:true}`

业务唯一键：`(task_id, type, payload_hash)`，由数据库唯一索引 `uq_op_request_task_type_payload` 保障，与状态无关。
参与 payload 哈希的字段：`service_name`、`env`、`version`、`rollback_version`；`reason` 属于非业务元数据，不参与去重。
同一任务重复提交相同 payload 时返回已有记录，不重复创建申请/审批，也不触发任何资源分配、权限开通或部署。
权限：`deploy.request`。错误：`VERSION_NOT_BUILDABLE`、`ROLLBACK_REQUIRED`、`PROJECT_ENV_MISMATCH`。

落地方式：变更单就是 `op_requests`（`type=deploy`、`status=pending_approval`、`approval_required=true`），
`change_id` 即该行主键；阶段六的审批流直接消费这条记录。

#### `trigger_deploy`
**写操作**。执行部署（模拟：同步完成，`deployments.status='success'` 并更新当前版本）。
| 入参 | 类型 | 必填 |
|---|---|---|
| actor / project_id / service_name / env / version | | 是 |
| rollback_version | str \| null | prod 必须与已审批 payload 相同；staging 的 None 与省略等价 |
| change_id | int | 是（必须已存在且 approved） |
| idempotency_key | str | 是 |

出参：`{deployment_id, change_id, status:"success", accepted_version, accepted_rollback_version, previous_version}`。
权限：`deploy.trigger`；且 `change_id` 对应的申请单必须 `approved`、审批单全部 `approved`，申请人必须是 actor（工具内独立校验，防跳过审批与冒用他人变更单）。
完整绑定：`service_name`、`env`、`version`、`rollback_version` 四个字段作为一个整体与审批 payload 做字典相等比较；prod 遗漏或篡改回滚版本返回 `CHANGE_PAYLOAD_MISMATCH`。直接 MCP 调用方执行已批准 prod 变更时必须传入相同 `rollback_version`。
执行成功后把变更单置为 `succeeded` 并写 `executed_at`，同一变更单不能二次部署。
错误：`CHANGE_NOT_APPROVED`、`CHANGE_PAYLOAD_MISMATCH`、`DEPLOY_IN_PROGRESS`、`VERSION_NOT_AVAILABLE`。

### 3.4 审计管理

#### `query_operation_history`
只读。| 入参：`actor`, `task_id?`, `project_id?`, `action?`, `created_from?`, `created_to?`, `limit`(1-100)。
出参：`{items:[{id, action, actor_type, actor_id, target_type, target_id, task_id, detail, created_at}], total}`。
权限：按任务查询时只允许任务 owner；按项目查询时要求 actor 是项目成员；不传过滤条件时只返回 actor 自己的记录。

## 4. 工具与策略引擎的职责边界

| 关注点 | 策略引擎（应用内核） | MCP 工具 |
|---|---|---|
| 配额是否够 | ✅ 判定并产出 violation | ✅ 只做二次校验，防被绕过 |
| 是否需审批 | ✅ 唯一裁决 | ❌ 不判断 |
| 时间窗口/冻结期 | ✅ | ❌ |
| actor 是否有权操作该项目 | ✅ | ✅（独立查库，不信任入参） |
| 是否可授予更高权限 | ✅ | ✅（ESCALATION_FORBIDDEN） |
| 变更单是否已审批 | ✅ | ✅（独立复核申请单 + approvals + 申请人） |
| 幂等与审计 | ✅ 应用侧记一次 | ✅ 工具侧记一次（双份，可交叉核对） |

设计意图：LLM 只能"选择调用哪个工具"，不能"决定是否合法"。即使模型被诱导直接调 `trigger_deploy`，工具层也会因 `change_id` 未审批而拒绝。

## 5. 错误码表

| code | HTTP 类比 | 含义 | retryable |
|---|---|---|---|
| INVALID_ARGUMENT | 422 | 入参不合法 | false |
| UNAUTHORIZED | 401 | 用户身份令牌缺失、伪造、actor 不一致或 claims 非法 | false |
| TOKEN_EXPIRED | 401 | 用户身份令牌已过期 | false |
| PERMISSION_DENIED | 403 | actor 无权 | false |
| NOT_FOUND | 404 | 资源/项目/变更单不存在 | false |
| QUOTA_EXCEEDED | 409 | 配额不足 | false |
| NO_RESOURCE_AVAILABLE | 409 | 无可用规格资源 | true（换规格后可重试，工具层视为 false，由策略层决定） |
| ZONE_ENV_MISMATCH | 409 | 资源 zone 与 env 空间不一致 | false |
| PROJECT_ENV_MISMATCH | 409 | 项目环境与请求不一致 | false |
| ESCALATION_FORBIDDEN | 403 | 越级授权 | false |
| VERSION_NOT_BUILDABLE | 409 | 版本不存在于可用清单 | false |
| ROLLBACK_REQUIRED | 409 | prod 缺少回滚版本 | false |
| CHANGE_NOT_APPROVED | 409 | 变更单未审批或审批记录不完整 | false |
| REQUEST_NOT_APPROVED | 409 | 资源/权限申请单未审批或审批记录不完整 | false |
| REQUEST_PAYLOAD_MISMATCH | 409 | 执行入参与已审批申请内容不一致 | false |
| DEPLOY_IN_PROGRESS | 409 | 同服务同环境存在进行中部署 | false |
| IDEMPOTENT_REPLAY | 200 | 幂等命中，返回首次结果 | false |
| INTERNAL_ERROR | 500 | 未预期异常 | true |

## 6. 测试策略

| 层级 | 方式 |
|---|---|
| 工具单测 | 内存 MCP 会话，直接 call_tool，覆盖合法/非法入参、越权、幂等重放 |
| 身份认证测试 | 合法/错误签名/过期/未生效/错误 aud/iss/缺字段/actor 冒充/工具绑定/无令牌；A 读取 B 任务审计、A 执行 B 申请均拒绝 |
| 越权测试 | actor 非项目成员调用 `create_resource_request` / `trigger_deploy` → `PERMISSION_DENIED`；actor 复用他人已审批申请 → `PERMISSION_DENIED` |
| 绕过测试 | 未审批 `change_id` / `request_id` → `CHANGE_NOT_APPROVED` / `REQUEST_NOT_APPROVED`；申请单 approved 但审批单 pending 同样拒绝；构造伪造 project_id → `PERMISSION_DENIED` |
| 篡改测试 | 执行参数与已审批 payload 不一致（规格、目标用户、权限码、版本等）→ `REQUEST_PAYLOAD_MISMATCH` / `CHANGE_PAYLOAD_MISMATCH` |
| 重复执行测试 | 同申请单换幂等键二次执行 → `REQUEST_NOT_APPROVED`；并发两个不同幂等键只有一次成功 |
| 业务幂等测试 | 同 task 同 payload 不同 key → 返回已有记录且 `deduplicated=true`；同 task 不同 payload / 不同 task 同 payload 正常新建；并发请求只落一行 |
| 迁移测试 | 无重复成功；有重复中止并输出 task_id/type/payload_hash/记录 ID；中止不改数据；清理后可重跑 |
| 契约测试 | 断言 10 个工具的输入 schema 与 `client/schemas.py` 完全一致（防两端漂移），所有工具均要求 `actor_token` |
| 协议冒烟 | 起真实 streamable-http server，客户端 `list_tools()` 返回 10 个工具，调用 1 个只读工具成功 |

## 7. 阶段五落地记录（与设计稿的差异）

实现代码：`app/mcp/schemas.py`（契约）、`app/mcp/server/{app,guard,database}.py`、`app/mcp/server/tools/*.py`、`app/mcp/client/manager.py`。

| # | 设计稿 | 实际落地 | 原因 |
|---|---|---|---|
| 1 | 幂等台账查 `executions` + `resource_allocations.idem_key` | 复用 `audit_logs`：写工具成功时同事务追加 `action='mcp.<tool>'`、`detail.idempotency_key`、`detail.result`；重放直接返回首次结果；同键先用 `pg_advisory_xact_lock` 串行化 | 阶段五不新增表（避免迁移与主数据表改造）；`executions` 属于任务域，阶段六接入 |
| 2 | `create_change_request` 无 `task_id` | 增加必填 `task_id`，并校验任务归属 | `op_requests.task_id` 非空外键，变更单必须挂在一次任务下 |
| 3 | `trigger_deploy` 返回 `status:"deploying"`，由回读验证 | 同步完成：`deployments.status='success'`，返回 `status:"success"`；变更单置 `succeeded` | 模拟系统无异步执行器；同步完成让"审批→部署→回读"在一次调用内可验证，且天然防二次部署 |
| 4 | 权限仅描述"`perm.grant`（仅 owner/maintainer）" | 显式能力模型：`ROLE_CAPABILITIES`（角色隐含能力）+ `permissions` 表追加；`CODE_MIN_ROLE` 拦截越级授权 | 让"角色"与"权限码"两类事实都能表达，且越级授予可用单测锁定 |
| 5 | `create_resource_request` 只按规格筛选资源池 | 额外按 `spec.zone` 的 `stg/prd` 前缀过滤；审批显式指定 `zone` 时改为精确匹配，不再回退 | 修复"staging 项目占用生产资源"的越界分配，并保证 zone 与审批绑定 |
| 5.1 | `trigger_deploy` 只比较 service/env/version | 增加必填校验的 `rollback_version`（staging 可为 None），四字段完整字典比较；返回 `accepted_rollback_version` | prod 回滚版本是审批与执行的绑定字段，不能被遗漏或替换 |
| 6 | `query_operation_history` 入参 `from`/`to` | 改为 `created_from`/`created_to` | `from` 是 Python 关键字，不能作为形参 |
| 7 | 服务端无独立会话管理 | `server/database.py` 惰性建池，并支持测试注入会话工厂 | 服务端是独立进程；测试不能另起一套连接配置 |

`gather` 节点注入结构（阶段六消费）：

```json
{
  "tool_context": {
    "checks": {"check_quota": {...}, "query_deployment": {...}, "check_permission": {...}},
    "errors": [{"tool": "query_deployment", "code": "MCP_UNAVAILABLE", "message": "..."}]
  }
}
```

工具失败只记入 `errors`，不阻断主流程；`project_id` 为空（用户没给项目）时整段跳过，不发起任何调用。
