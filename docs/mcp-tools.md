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

统一 `guard` 装饰器负责：Pydantic 入参校验（非法 → `INVALID_ARGUMENT`）→ actor 存在性/项目成员校验（→ `PERMISSION_DENIED`）→ 幂等（写工具）→ 审计 → 异常包装（未预期异常 → `INTERNAL_ERROR`，不泄露堆栈）。

## 3. 工具清单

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
**写操作**。按规格分配资源（模拟：从 available 池中取一台匹配资源并置 allocated + 绑定项目）。
| 入参 | 类型 | 必填 | 说明 |
|---|---|---|---|
| actor | int | 是 | |
| project_id | int | 是 | |
| resource_type | str | 是 | |
| cpu / memory_gb / disk_gb | number | 是 | |
| count | int (1-5) | 是 | |
| env | `staging`\|`prod` | 是 | prod 需更高权限 |
| idempotency_key | str | 是 | `{task_id}:{step}:{tool}:{hash}` |

出参 `data`：`{resource_ids:[...], codes:["vm-stg-0007"], project_id}`。
权限：actor 为 owner/maintainer/developer；`env=prod` 仅 owner/maintainer。
幂等：同 key 直接返回首次结果（查 `executions` + 工具级 `resource_allocations.idem_key`）。
错误：`NO_RESOURCE_AVAILABLE`、`QUOTA_EXCEEDED`、`PROJECT_ENV_MISMATCH`。

### 3.2 权限管理

#### `query_project_members`
只读。| 入参：`actor`, `project_id`, `role?`。出参：`{items:[{user_id, username, role, joined_at}], total}`。权限：项目成员。

#### `check_permission`
只读。| 入参：`actor`, `project_id`, `user_id`, `permission_codes[]`。
出参：`{user_id, grants:[{code, granted: bool, expires_at, source}], all_granted: bool}`。
权限：项目成员。用于策略引擎的"是否已有权限/避免重复授予"判定。

#### `grant_permission`
**写操作**。| 入参：`actor`, `project_id`, `user_id`, `codes[]`, `expires_at?`, `idempotency_key`。
行为：校验 actor 具备 `perm.grant` 权限且目标用户是项目成员 → upsert `permissions`（活跃唯一约束，重复授予视为幂等成功）。
出参：`{user_id, granted:[{code, expires_at, status}], skipped:[...]}`。
权限：`perm.grant`（仅 owner/maintainer）；**不可授予高于自身的权限码**（角色级别比较）。
错误：`PERMISSION_DENIED`、`INVALID_TARGET_USER`、`ESCALATION_FORBIDDEN`。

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

出参：`{change_id, request_no, status:"registered", risk_hint, task_status}`。
权限：`deploy.request`。错误：`VERSION_NOT_BUILDABLE`、`ROLLBACK_REQUIRED`、`PROJECT_ENV_MISMATCH`。

落地方式：变更单就是 `op_requests`（`type=deploy`、`status=pending_approval`、`approval_required=true`），
`change_id` 即该行主键；阶段六的审批流直接消费这条记录。

#### `trigger_deploy`
**写操作**。执行部署（模拟：同步完成，`deployments.status='success'` 并更新当前版本）。
| 入参 | 类型 | 必填 |
|---|---|---|
| actor / project_id / service_name / env / version | | 是 |
| change_id | int | 是（必须已存在且 approved） |
| idempotency_key | str | 是 |

出参：`{deployment_id, change_id, status:"success", accepted_version, previous_version}`。
权限：`deploy.trigger`；且 `change_id` 必须为 approved 状态（工具内校验，防跳过审批）。
执行成功后把变更单置为 `succeeded` 并写 `executed_at`，同一变更单不能二次部署。
错误：`CHANGE_NOT_APPROVED`、`DEPLOY_IN_PROGRESS`、`VERSION_NOT_AVAILABLE`。

### 3.4 审计管理

#### `query_operation_history`
只读。| 入参：`actor`, `task_id?`, `project_id?`, `action?`, `created_from?`, `created_to?`, `limit`(1-100)。
出参：`{items:[{id, action, actor_type, actor_id, target_type, target_id, task_id, detail, created_at}], total}`。
权限：actor 只能查自己可见项目范围内的记录（`project_id` 必须为其成员项目；不传则限本 actor 相关）。

## 4. 工具与策略引擎的职责边界

| 关注点 | 策略引擎（应用内核） | MCP 工具 |
|---|---|---|
| 配额是否够 | ✅ 判定并产出 violation | ✅ 只做二次校验，防被绕过 |
| 是否需审批 | ✅ 唯一裁决 | ❌ 不判断 |
| 时间窗口/冻结期 | ✅ | ❌ |
| actor 是否有权操作该项目 | ✅ | ✅（独立查库，不信任入参） |
| 是否可授予更高权限 | ✅ | ✅（ESCALATION_FORBIDDEN） |
| 变更单是否已审批 | ✅ | ✅（CHANGE_NOT_APPROVED） |
| 幂等与审计 | ✅ 应用侧记一次 | ✅ 工具侧记一次（双份，可交叉核对） |

设计意图：LLM 只能"选择调用哪个工具"，不能"决定是否合法"。即使模型被诱导直接调 `trigger_deploy`，工具层也会因 `change_id` 未审批而拒绝。

## 5. 错误码表

| code | HTTP 类比 | 含义 | retryable |
|---|---|---|---|
| INVALID_ARGUMENT | 422 | 入参不合法 | false |
| PERMISSION_DENIED | 403 | actor 无权 | false |
| NOT_FOUND | 404 | 资源/项目/变更单不存在 | false |
| QUOTA_EXCEEDED | 409 | 配额不足 | false |
| NO_RESOURCE_AVAILABLE | 409 | 无可用规格资源 | true（换规格后可重试，工具层视为 false，由策略层决定） |
| PROJECT_ENV_MISMATCH | 409 | 项目环境与请求不一致 | false |
| ESCALATION_FORBIDDEN | 403 | 越级授权 | false |
| VERSION_NOT_BUILDABLE | 409 | 版本不存在于可用清单 | false |
| ROLLBACK_REQUIRED | 409 | prod 缺少回滚版本 | false |
| CHANGE_NOT_APPROVED | 409 | 变更单未审批 | false |
| DEPLOY_IN_PROGRESS | 409 | 同服务同环境存在进行中部署 | false |
| IDEMPOTENT_REPLAY | 200 | 幂等命中，返回首次结果 | false |
| INTERNAL_ERROR | 500 | 未预期异常 | true |

## 6. 测试策略

| 层级 | 方式 |
|---|---|
| 工具单测 | 内存 MCP 会话，直接 call_tool，覆盖合法/非法入参、越权、幂等重放 |
| 越权测试 | actor 非项目成员调用 `create_resource_request` / `trigger_deploy` → `PERMISSION_DENIED` |
| 绕过测试 | 未审批 `change_id` 调 `trigger_deploy` → `CHANGE_NOT_APPROVED`；构造伪造 project_id → `PERMISSION_DENIED` |
| 幂等测试 | 同 `idempotency_key` 调两次，断言只产生一条资源分配记录且返回一致 |
| 契约测试 | 断言 10 个工具的输入 schema 与 `client/schemas.py` 完全一致（防两端漂移） |
| 协议冒烟 | 起真实 streamable-http server，客户端 `list_tools()` 返回 10 个工具，调用 1 个只读工具成功 |

## 7. 阶段五落地记录（与设计稿的差异）

实现代码：`app/mcp/schemas.py`（契约）、`app/mcp/server/{app,guard,database}.py`、`app/mcp/server/tools/*.py`、`app/mcp/client/manager.py`。

| # | 设计稿 | 实际落地 | 原因 |
|---|---|---|---|
| 1 | 幂等台账查 `executions` + `resource_allocations.idem_key` | 复用 `audit_logs`：写工具成功时同事务追加 `action='mcp.<tool>'`、`detail.idempotency_key`、`detail.result`；重放直接返回首次结果；同键先用 `pg_advisory_xact_lock` 串行化 | 阶段五不新增表（避免迁移与主数据表改造）；`executions` 属于任务域，阶段六接入 |
| 2 | `create_change_request` 无 `task_id` | 增加必填 `task_id`，并校验任务归属 | `op_requests.task_id` 非空外键，变更单必须挂在一次任务下 |
| 3 | `trigger_deploy` 返回 `status:"deploying"`，由回读验证 | 同步完成：`deployments.status='success'`，返回 `status:"success"`；变更单置 `succeeded` | 模拟系统无异步执行器；同步完成让"审批→部署→回读"在一次调用内可验证，且天然防二次部署 |
| 4 | 权限仅描述"`perm.grant`（仅 owner/maintainer）" | 显式能力模型：`ROLE_CAPABILITIES`（角色隐含能力）+ `permissions` 表追加；`CODE_MIN_ROLE` 拦截越级授权 | 让"角色"与"权限码"两类事实都能表达，且越级授予可用单测锁定 |
| 5 | `create_resource_request` 只按规格筛选资源池 | 额外按 `spec.zone` 的 `stg/prd` 前缀过滤 | 修复"staging 项目占用生产资源"的越界分配 |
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

