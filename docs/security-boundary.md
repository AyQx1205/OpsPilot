# OpsPilot 身份认证边界与生产前置要求

> 本文区分「当前开发态能力」与「生产部署前置要求」。REST 层已支持 OIDC JWT 资源服务器（`AUTH_MODE=oidc_jwt`）；MCP 用户令牌仍为对称 HMAC，且不做 `jti` 一次性拒绝名单。

## 1. 当前开发态能力

| 能力 | 当前实现 | 性质 |
|---|---|---|
| 对外 API 用户身份 | `AUTH_MODE=oidc_jwt`：Bearer JWT（验签 + iss/aud/exp/nbf/sub/kid）；`dev_header`：请求头 `X-User-Id` | 生产固定 `oidc_jwt`；`dev_header` 仅 local/test |
| 管理员接口 | 默认不注册；`DEMO_ADMIN_ENABLED=true` 且 local/test 才挂载，并仍要求 `X-Admin-Token` + `ADMIN_TOKEN` | 开发态共享令牌 + 环境开关；docker 开启会启动失败 |
| MCP 服务身份 | `Authorization: Bearer <MCP_SERVICE_TOKEN>` | 只证明调用方是 OpsPilot 主应用/Worker |
| MCP 用户身份 | 工具入参 `actor_token`（HMAC-SHA256 短时令牌） | 开发态内部身份传递 |
| 用户令牌签发方 | 主应用/Worker，使用 `MCP_USER_TOKEN_SECRET` | 对称共享密钥 |
| 用户令牌验签方 | MCP Server，使用同一 `MCP_USER_TOKEN_SECRET` | 只验签，不查询外部 IdP |
| 令牌有效期 | 默认 300 秒，最大 3600 秒 | 短时凭证 |
| 重放控制 | 不做 `jti` 一次性拒绝 | TTL 内允许重放 |

### 1.1 用户令牌传递链路

```
Authorization: Bearer <JWT>（AUTH_MODE=oidc_jwt，验签后取 sub）
  或 X-User-Id（AUTH_MODE=dev_header，仅 local/test）
  → FastAPI 解析 Principal（external_subject 或 user_id）
  → users.external_subject 映射本地活跃用户（OIDC 模式）
  → Task.user_id 落库
  → run_task 读取 Task.user_id
  → MCPToolClient 签发 actor_token（sub=user_id，tool=当前工具）
  → HTTP: Authorization: Bearer <MCP_SERVICE_TOKEN> + JSON-RPC body 中的 actor_token
  → MCP Server: 服务令牌校验 → 用户令牌验签 → actor == sub
  → 以 sub 查库，执行项目/能力/申请单归属校验
```

令牌 claims：`sub`、`tool`、`iat`、`exp`、`jti`、`iss=opspilot-api`、`aud=opspilot-mcp`。
令牌绑定工具名，读工具的令牌不能用于写工具。

### 1.2 REST 认证与项目授权（OPS-003）

| 控制 | 实现 | 边界 |
|---|---|---|
| 认证模式 | `AUTH_MODE` 必填，`oidc_jwt` / `dev_header` 互斥、互不回退；docker 禁止 `dev_header` | 缺失或非法模式启动失败，不静默降级 |
| JWT 校验 | PyJWT + 非对称算法白名单；强制 `kid`、签名、`iss`、`aud`、`exp`、`sub`；`nbf` 可选，存在时必须是整数并校验 | 无效令牌 401；不解析未验签 claims |
| OIDC 传输安全 | docker/生产强制 HTTPS 的 `OIDC_ISSUER`/`OIDC_JWKS_URL`；local/test 可显式 HTTP；httpx 默认证书校验且不跟随重定向 | HTTP 生产配置启动即拒绝 |
| JWKS 缓存 | TTL 缓存、未知 `kid` 单次强制刷新、刷新冷却；支持 key rotation | 缓存未过期时 IdP 不可用可用缓存 key；TTL 过期且刷新失败 → 503，不使用过期公钥；`jku`/`x5u` 一律忽略 |
| 主体映射 | JWT `sub` → `users.external_subject`（可空、唯一） | 只映射活跃本地用户；不按 username/email 回退、不自动建用户 |
| 项目授权 | `AuthorizationService` 统一成员关系/角色/对象归属/可见项目集合；SQL `IN` 收窄 | 对象详情不存在与无权访问同为 404 |
| 任务边界 | 任务及其申请/执行子资源仅 owner | 同项目成员也不可见 |
| 申请/审批读 | 项目成员可见 | 写审批仍走 OPS-001 领域命令 |
| 管理员 | 仅 `X-Admin-Token`，且仅在 demo 模式下注册路由 | JWT claims（含 admin 声明）、项目 owner、普通用户身份均不能访问；默认关闭时 404 |
| 模拟管理开关 | `DEMO_ADMIN_ENABLED` 默认 false；仅 local/test 可开启，docker 校验失败 | 关闭时 seed/reset 不注册（404、OpenAPI 不出现） |
| 审计保留 | reset 只删流程表，不删 `audit_logs`；seed/reset 成功在同一事务写 `admin.*.completed` SYSTEM 审计 | 历史审计不可被 reset 清除；操作失败回滚不留完成审计 |

## 2. 当前 HMAC 共享密钥的信任边界

- `MCP_USER_TOKEN_SECRET` 同时存在于主应用/Worker 与 MCP Server 的运行环境中。
- **能读取该密钥的一方可以为任意用户签发令牌**；因此密钥必须放在受控的密钥管理/环境变量系统中，不能进入代码仓库、日志、镜像层或客户端。
- 仅持有 `MCP_SERVICE_TOKEN` 的调用方无法伪造用户令牌；服务令牌与用户令牌是两层独立凭证。
- MCP Server 只验证令牌，不自行签发；它无法区分“主应用正常签发”和“主应用被攻陷后伪造”。
- 当前为对称 HMAC，验签方也具备签发能力；生产应改为非对称签名（见第 4 节）。

## 3. 凭证不得写入日志与 Trace

- `guard.sanitize_arguments` 在幂等重放指纹、成功审计、拒绝审计中剔除 `actor_token`。
- `executions.request_payload` 不包含令牌；令牌由 `MCPToolClient` 在调用时注入。
- Langfuse metadata 只包含 `task_id/user_id/project_id`，不包含令牌。
- 应用日志只记录工具名、错误码与耗时，不记录工具入参。
- 生产环境不得开启会打印完整工具入参的 MCP SDK DEBUG 日志。

## 4. 生产部署前置要求

| # | 前置要求 | 原因 |
|---|---|---|
| 1 | 生产固定 `AUTH_MODE=oidc_jwt`，并配置 `OIDC_ISSUER`/`OIDC_AUDIENCE`/`OIDC_JWKS_URL` | `dev_header` 的请求头可被任意伪造；OIDC 模式完全忽略该头 |
| 2 | 将对称 HMAC 替换为非对称签名（如 EdDSA/RS256） | 让 MCP Server 只持有公钥，失去伪造用户令牌的能力 |
| 3 | MCP 通信启用 TLS（建议 mTLS） | 令牌与服务令牌目前在 JSON-RPC body / Header 中传输，明文网络可被截获 |
| 4 | `MCP_SERVICE_TOKEN`、`MCP_USER_TOKEN_SECRET` 使用强随机值并放入密钥管理系统 | 禁止使用 `dev-mcp-token`、`dev-mcp-user-secret` 等开发默认值 |
| 5 | 禁止使用 `AUTH_MODE=dev_header`（docker 环境配置校验会直接拒绝） | 生产不能接受可信头身份 |
| 6 | 关闭工具入参 DEBUG 日志与请求体采集 | 防止 `actor_token` 进入日志/APM/Trace |
| 7 | 为令牌设置短 TTL，并保证 API 与 MCP 时钟同步 | 当前不做 `jti` 一次性拒绝，TTL 是主要时间边界 |
| 8 | 依赖写操作幂等键、已审批申请单消费和数据库唯一约束 | TTL 内令牌可重放；写操作不能只依赖令牌 |

## 5. 当前 TTL 内重放风险与缓解

- 令牌在有效期内可被重复使用；`jti` 仅用于追踪，不进入拒绝名单。
- 读操作重放最多重复读取同一用户有权访问的数据。
- 写操作重放由以下机制约束：
  - 同一个 `idempotency_key` 返回首次结果（`meta.replayed=true`）；
  - 已审批申请单执行后置为 `succeeded`，换幂等键再次执行会被拒绝；
  - `(task_id, type, payload_hash)` 数据库唯一索引防止重复申请；
  - 审计记录保证可追溯。
- 生产若需要严格一次性令牌，应引入 `jti` 拒绝名单（Redis/数据库）并接受重试语义变化；本轮明确不做。

## 6. 审批决定的授权边界（OPS-001）

审批不是"谁能投递消息谁就能批准"，授权只在领域层成立：

| 层 | 当前实现 | 性质 |
|---|---|---|
| 审批写入口 | `workflow_service.record_approval_decision`（唯一） | 同一事务内完成授权、整单迁移与审计 |
| 授权校验 | 审批人存在且启用 → 项目成员 → 满足该任务最高 `required_role` → `approved` 禁止自审批 | 不依赖 API 层预检 |
| 重复/过期 | 必须仍为 `pending`，重复处理 409；过期 409，仍需走超时服务 | 不改变既有语义 |
| 系统超时 | `expire_approvals`（脚本 / Celery beat） | 唯一不经人工命令的迁移路径 |
| 队列消息 | `{"approval_resume": true}` | **只唤醒，不授权**；携带决定内容的旧格式一律拒绝 |
| 图节点 | `approve` 恢复后只读取 `get_task_approval_resolution` | 不写审批单，不重复写审批审计 |

安全性质：

- 能向 Redis/Celery 投递消息的一方无法批准或拒绝审批：消息里没有任何审批内容，worker 只按数据库已有结果恢复。
- 伪造、重复、迟到或与任务当前状态不匹配的恢复信号被安全忽略（结构化告警 + 确认消息），等待中的任务不会被改成 `failed`，也不会产生执行副作用。
- 审批状态不一致（pending 与终态混合、不同终态混合、申请单已漂移）时 fail-closed：拒绝恢复，不擅自修正数据。
- `approver_id`/`comment`/`decided_at` 全部来自数据库；系统超时的审批人为 `NULL`，不从消息伪造用户 ID。

## 7. 基础设施凭证与网络边界（OPS-002）

| 控制 | 当前实现 | 边界/说明 |
|---|---|---|
| 五类凭证强校验 | `ADMIN_TOKEN`、`MCP_SERVICE_TOKEN`、`MCP_USER_TOKEN_SECRET`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD` 在任何环境都强制校验：至少 32 位、至少 8 种不同字符、非历史默认值、不含空白/换行/控制字符、不匹配常见可猜测模式 | 缺失、过短、弱值或可猜测值导致启动失败；错误信息只报变量名与规则，不回显值；不强制大小写/符号组合（hex、base64、URL-safe 均可） |
| 无弱默认值 | 删除 `dev-admin-token` 自动注入、`dev-mcp-token`、`dev-mcp-user-secret`、`DEV_USER_TOKEN_SECRET`、Compose 中的 `opspilot` 密码与 `minioadmin` | 旧 `.env` 必须按 README 迁移；不保留兼容弱值 |
| 凭证保护 | 凭证与 API Key 字段使用 `SecretStr`，只在建立连接/校验身份时取值 | 不进入 repr、异常消息、健康响应；`/readyz` 只返回检查项名称 |
| 连接 URL 构造 | PostgreSQL/Redis 以 `POSTGRES_*` / `REDIS_*` 组件为主；原始密码由 SQLAlchemy URL / percent-encoding 拼装，psycopg DSN 重新编码 | 密码可含 `@ : / ? # % + 空格` 等特殊字符；显式 `DATABASE_URL`/`REDIS_URL` 仅作兼容覆盖且必须自行编码 |
| Redis 认证 | Compose 使用 `requirepass`；健康检查使用 `REDISCLI_AUTH`；应用缓存/锁/幂等键与 Celery broker/backend 使用同一连接 URL 与密码 | 命令与健康检查不出现密码字面值（容器变量注入） |
| PostgreSQL 认证 | Compose 要求强密码；健康检查通过 `psql` + `SELECT 1` 真实登录查询 | 不再使用只探测端口的 `pg_isready` |
| 端口暴露 | 默认 Compose 不发布任何宿主机端口；`docker-compose.dev.yml` 的发布端口全部绑定 `127.0.0.1` | 生产通过网关/内网访问；不要用 dev overlay 暴露公网 |
| MinIO（Milvus profile） | 去除内置弱默认值；未启用 profile 时不要求凭证；启用后容器启动脚本校验非空 | Etcd / Milvus / MinIO 自身仍不在本轮认证改造范围 |
| `.env` 生成 | `scripts/generate_env.py` 生成随机强凭证，拒绝覆盖已有文件，不回显密钥 | 生成的 `.env` 仍需妥善保管，不得提交版本库 |

### 7.1 仍不在本轮范围

- **Etcd 认证**：Milvus standalone profile 的 Etcd 未启用认证/TLS，仍依赖内部网络隔离。
- **TLS / mTLS**：PostgreSQL、Redis、API、MCP、Milvus 未在本轮启用 TLS；生产需在网关/驱动层补齐。
- **密钥管理与轮换**：未接入 KMS/Vault，没有自动轮换与吊销流程；`.env` 文件本身未加密。
- **Docker secrets**：Compose 仍通过环境变量传递凭证（容器内可见），生产建议改用 secrets。
- **网络隔离**：Compose 未定义自定义网络策略/防火墙规则；依赖部署环境网络边界。
- **审计**：本轮未新增“谁修改了基础设施配置”的审计记录，配置校验失败只写启动错误日志。

## 8. 任务执行一致性与并发（OPS-004）

| 控制 | 实现 | 边界 |
|---|---|---|
| 执行互斥 | 任务级 PostgreSQL session advisory lock，图执行全程持有 | 连接断开自动释放；Redis 不再参与正确性判定，故障不放行 |
| 执行租约 | `lease_owner/lease_token/lease_expires_at` 原子抢占 + TTL/3 心跳 | 过期后可被接管；旧 Worker 写入被 fence 拒绝（`LEASE_LOST`） |
| 状态机 | 仅 queued + 非 idle action + 版本匹配可认领；认领同事务置 running | waiting 状态不会被直接执行；续租只对 running 生效 |
| 结果 fencing | Task / Request / Execution / Event 写入校验 `lease_token` | 旧 Worker 零写入；不覆盖新 Worker 的终态 |
| 持久动作 | `tasks.action` + `action_version`；队列仅传 task_id + 版本 | 重复/迟到消息按版本跳过；不依赖消息内容授权 |
| clarify 令牌 | 中断发放一次性 `resume_token`，API 原子消费 | 重复/迟到提交 409；上一轮令牌不能恢复下一轮 |
| checkpoint 对账 | 无 checkpoint 失败；原中断 resume；新中断/END 投影；resume 已消费用 None 继续；clarify 按轮次防止旧输入 | 不重复执行、不卡死、不复用旧澄清 |
| snapshot 读取异常 | 不执行图、不判 failed，租约回 queued 由扫描重试 | 与“确实无 checkpoint”区分；后者 fail-closed |
| 租约释放 | 退出时 abandon 未投影的 running → queued；扫描兜底 running 且租约 NULL/过期 | 非终态任务不会永久停在 running+无租约 |
| 结果不确定 | 传输中断写 `executions.status=unknown` + `EXECUTION_UNKNOWN` | 不谎报失败、不伪装回滚；申请保持未终结状态待人工核对 |
| 恢复扫描 | beat 扫描 queued 未投递与 running 过期租约 | 只是重新投递，互斥仍由 advisory lock + 租约保证 |
| 投递失败 | broker 失败保持 queued + action/version | 不写 failed；由恢复扫描重投 |
| 终态收尾 | 成功 Execution→succeeded；未尝试→cancelled；策略阻断→failed；pending 审批→cancelled | 不伪造成功、不留下悬空审批 |
| 审批命令 | 锁 Task 后要求 waiting_approval + pending approval | 已终结任务不能被审批命令重新打开 |

## 9. 相关代码

- 令牌签发/验签：[app/mcp/auth.py](../app/mcp/auth.py)
- 服务端身份校验：[app/mcp/server/guard.py](../app/mcp/server/guard.py)
- 客户端身份注入：[app/mcp/client/manager.py](../app/mcp/client/manager.py)
- 任务身份来源：[app/agent/runner.py](../app/agent/runner.py)
- 审批授权与结果读取：[app/services/workflow_service.py](../app/services/workflow_service.py)
- 审批恢复信号与跳过判断：[app/agent/runner.py](../app/agent/runner.py)、[app/services/task_dispatch.py](../app/services/task_dispatch.py)、[app/worker/tasks.py](../app/worker/tasks.py)
- 配置硬化：[app/core/config.py](../app/core/config.py)
- 配置生成：[scripts/generate_env.py](../scripts/generate_env.py)
- 租约与 advisory lock：[app/services/lease_service.py](../app/services/lease_service.py)
- 任务状态落库与对账：[app/services/task_service.py](../app/services/task_service.py)
- Compose：[docker-compose.yml](../docker-compose.yml)、[docker-compose.dev.yml](../docker-compose.dev.yml)
- 工具契约：[docs/mcp-tools.md](mcp-tools.md)
