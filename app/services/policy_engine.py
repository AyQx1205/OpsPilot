"""确定性策略引擎（阶段六，唯一裁决点）。

main.md 第七节列出的七项检查在这里落成 **六条规则 + 输出层风险分级**：

| main.md 检查项 | 本模块落点 |
|---|---|
| 项目归属检查 | 规则 `project_scope`（含角色边界、项目环境一致性） |
| 资源配额检查 | 规则 `quota` |
| 用户权限检查 | 规则 `permission`（目标成员、越级、高危码到期时间） |
| 部署时间窗口检查 | 规则 `deploy_window`（工作日 10:00–18:00 + 冻结期） |
| 重复申请检查 | 规则 `duplicate` |
| 部署可行性（版本/回滚） | 规则 `deploy_feasibility`（DC-001 §1.2、§4.1） |
| 风险等级判断、审批要求判断 | 输出层 `_risk_level` / `approval_required` |

聚合策略是 **fail-closed**：
1. 任一 fatal 违规 → `deny`；
2. 规则所需证据缺失（MCP 查不到/没查） → 视为违规，不允许"没查到就放行"；
3. 本模块只做纯判定，不访问数据库、不产生副作用，便于单测与复用。

所有时间由调用方以业务时区的 aware datetime 传入；本模块内部不取系统时间。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from pydantic import ValidationError

from app.db.models.enums import UserRole
from app.mcp.server.guard import CODE_MIN_ROLE, DEFAULT_CODE_MIN_ROLE, ROLE_CAPABILITIES, ROLE_RANK
from app.schemas.request_payload import validate_payload

Violation = dict[str, Any]

RULE_NAMES: tuple[str, ...] = (
    "zone_env",
    "project_scope",
    "quota",
    "permission",
    "deploy_feasibility",
    "deploy_window",
    "duplicate",
)

# 变更窗口（工作日，闭开区间 [10:00, 18:00)）与冻结期规则见 DC-001 §2
CHANGE_WINDOW_START = 10
CHANGE_WINDOW_END = 18
# 单次资源申请数量上限，见 RS-001 §3.1
MAX_RESOURCE_COUNT = 4
# 高危权限码，见 PM-001 §3.2
HIGH_RISK_CODES = frozenset({"deploy.trigger", "perm.grant"})

RISK_RESOURCE = 2
RISK_PERMISSION_NORMAL = 1
RISK_PERMISSION_HIGH = 2
RISK_DEPLOY_STAGING = 2
RISK_DEPLOY_PROD = 3


@dataclass(frozen=True, slots=True)
class ProjectFacts:
    """判定所需的最小项目事实，由服务层从数据库读出后传入。"""

    project_id: int
    code: str
    env: str
    owner_id: int
    actor_role: str | None


@dataclass(frozen=True, slots=True)
class Evidence:
    """按 draft 下标归集的只读取证结果；缺失即"证据不足"。"""

    quota: dict[int, dict[str, Any]] = field(default_factory=dict)
    deployment: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    members: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    permission: dict[int, dict[str, Any]] = field(default_factory=dict)
    duplicate: dict[int, dict[str, Any]] = field(default_factory=dict)


def _v(rule: str, code: str, message: str, *, fatal: bool = True) -> Violation:
    return {"rule": rule, "code": code, "message": message, "fatal": fatal}


def _payload(draft: dict[str, Any], rule: str) -> tuple[dict[str, Any] | None, list[Violation]]:
    """强校验 payload；不合法直接按该规则下的 INVALID_PAYLOAD 阻断。"""
    try:
        return validate_payload(draft["type"], draft["payload"]), []
    except ValidationError as exc:
        first = exc.errors()[0]
        field_name = ".".join(str(part) for part in first.get("loc", ()))
        return None, [
            _v(rule, "INVALID_PAYLOAD", f"{draft['type']} 申请参数不合法：{field_name} {first['msg']}")
        ]


# ------------------------------ 规则 1：项目归属 ------------------------------


def check_zone_env(drafts: list[dict[str, Any]]) -> list[Violation]:
    """资源 zone 必须与 env 空间一致（独立于 Pydantic 的确定性检查）。"""
    violations: list[Violation] = []
    for draft in drafts:
        if draft.get("type") != "resource":
            continue
        payload = draft.get("payload") or {}
        zone = payload.get("zone")
        if zone is None:
            continue
        env = payload.get("env")
        expected_prefix = "prd-" if env == "prod" else "stg-"
        if not isinstance(zone, str) or not zone.startswith(expected_prefix):
            violations.append(
                _v(
                    "zone_env",
                    "ZONE_ENV_MISMATCH",
                    f"资源 zone={zone} 与 env={env} 不匹配，必须使用 {expected_prefix} 空间",
                )
            )
    return violations


def check_project_scope(
    drafts: list[dict[str, Any]], project: ProjectFacts | None
) -> list[Violation]:
    if project is None:
        return [_v("project_scope", "PROJECT_NOT_FOUND", "未能确定申请所属项目，无法判定归属")]
    if project.actor_role is None:
        return [
            _v(
                "project_scope",
                "NOT_PROJECT_MEMBER",
                f"申请人不是项目 {project.code} 的成员，不能发起申请",
            )
        ]

    role = UserRole(project.actor_role)
    violations: list[Violation] = []
    if role == UserRole.VIEWER:
        violations.append(
            _v("project_scope", "ROLE_NOT_ALLOWED", "viewer 角色只能查看，不能发起任何申请")
        )

    for draft in drafts:
        if draft["type"] not in {"resource", "permission", "deploy"}:
            violations.append(
                _v("project_scope", "UNSUPPORTED_REQUEST_TYPE", f"不支持的申请类型：{draft['type']}")
            )
            continue
        payload, invalid = _payload(draft, "project_scope")
        violations.extend(invalid)
        if payload is None:
            continue

        if draft["type"] == "resource":
            if payload.get("env") == "prod":
                violations.append(
                    _v(
                        "project_scope",
                        "PROD_RESOURCE_NEEDS_REVIEW",
                        "生产环境资源不适用常规申请，须走容量评审流程",
                    )
                )
            elif project.env != "staging":
                violations.append(
                    _v(
                        "project_scope",
                        "RESOURCE_ENV_UNSUPPORTED",
                        f"项目 {project.code} 不是测试环境，不能申请测试资源",
                    )
                )
            if "resource.request" not in ROLE_CAPABILITIES[role]:
                violations.append(
                    _v("project_scope", "ROLE_NOT_ALLOWED", f"角色 {role.value} 不能申请资源")
                )
        elif draft["type"] == "permission":
            if "perm.grant" not in ROLE_CAPABILITIES[role]:
                violations.append(
                    _v("project_scope", "ROLE_NOT_ALLOWED", f"角色 {role.value} 不具备授权能力")
                )
        elif draft["type"] == "deploy":
            if payload.get("env") != project.env:
                violations.append(
                    _v(
                        "project_scope",
                        "PROJECT_ENV_MISMATCH",
                        f"项目 {project.code} 的环境是 {project.env}，与申请的 {payload.get('env')} 不一致",
                    )
                )
            if "deploy.request" not in ROLE_CAPABILITIES[role]:
                violations.append(
                    _v("project_scope", "ROLE_NOT_ALLOWED", f"角色 {role.value} 不能发起部署变更")
                )
    return violations


# ------------------------------ 规则 2：资源配额 ------------------------------


def check_quota(drafts: list[dict[str, Any]], evidence: Evidence) -> list[Violation]:
    violations: list[Violation] = []
    for index, draft in enumerate(drafts):
        if draft["type"] != "resource":
            continue
        payload, invalid = _payload(draft, "quota")
        violations.extend(invalid)
        if payload is None:
            continue

        count = int(payload.get("count") or 1)
        if count > MAX_RESOURCE_COUNT:
            violations.append(
                _v(
                    "quota",
                    "COUNT_EXCEEDS_LIMIT",
                    f"单次申请数量 {count} 台超过上限 {MAX_RESOURCE_COUNT} 台，请拆分申请",
                )
            )

        quota = evidence.quota.get(index)
        if quota is None:
            violations.append(
                _v("quota", "EVIDENCE_MISSING", "未取得配额用量证据，按 fail-closed 判定为不可执行")
            )
            continue
        if not quota.get("fits", False):
            violations.append(
                _v(
                    "quota",
                    "QUOTA_EXCEEDED",
                    f"项目配额不足（剩余 {quota.get('remaining')}），请先扩容或退还资源",
                )
            )
            continue

        remaining = quota.get("remaining") or {}
        need_cpu = float(payload.get("cpu") or 0) * count
        need_memory = float(payload.get("memory_gb") or 0) * count
        if need_cpu > float(remaining.get("cpu") or 0):
            violations.append(
                _v(
                    "quota",
                    "QUOTA_EXCEEDED",
                    f"CPU 配额不足：需要 {need_cpu:g} 核，剩余 {remaining.get('cpu')} 核",
                )
            )
        if need_memory > float(remaining.get("memory_gb") or 0):
            violations.append(
                _v(
                    "quota",
                    "QUOTA_EXCEEDED",
                    f"内存配额不足：需要 {need_memory:g}G，剩余 {remaining.get('memory_gb')}G",
                )
            )
    return violations


# ------------------------------ 规则 3：授权边界 ------------------------------


def check_permission(
    drafts: list[dict[str, Any]], project: ProjectFacts | None, evidence: Evidence
) -> list[Violation]:
    violations: list[Violation] = []
    actor_role = UserRole(project.actor_role) if project and project.actor_role else None

    for index, draft in enumerate(drafts):
        if draft["type"] != "permission":
            continue
        payload, invalid = _payload(draft, "permission")
        violations.extend(invalid)
        if payload is None:
            continue

        codes = [str(code) for code in payload.get("codes") or []]
        if actor_role is not None:
            for code in codes:
                required = CODE_MIN_ROLE.get(code, DEFAULT_CODE_MIN_ROLE)
                if ROLE_RANK[actor_role] < ROLE_RANK[required]:
                    violations.append(
                        _v(
                            "permission",
                            "ESCALATION_FORBIDDEN",
                            f"角色 {actor_role.value} 不能授予 {code}（需要 {required.value} 及以上）",
                        )
                    )

        if not payload.get("expires_at") and any(code in HIGH_RISK_CODES for code in codes):
            violations.append(
                _v(
                    "permission",
                    "HIGH_RISK_EXPIRY_MISSING",
                    "高危权限码（deploy.trigger / perm.grant）应附加到期时间",
                    fatal=False,
                )
            )

        members = evidence.members.get(index)
        if members is None:
            violations.append(
                _v(
                    "permission",
                    "EVIDENCE_MISSING",
                    "未取得项目成员证据，无法确认被授权人资格",
                )
            )
            continue
        target_name = str(payload.get("target_user"))
        target = next((item for item in members if item.get("username") == target_name), None)
        if target is None:
            violations.append(
                _v(
                    "permission",
                    "TARGET_NOT_MEMBER",
                    f"目标用户 {target_name} 不是项目成员，不能授予项目内权限",
                )
            )
            continue

        target_role_value = target.get("role")
        if isinstance(target_role_value, str):
            target_role = UserRole(target_role_value)
            for code in codes:
                required = CODE_MIN_ROLE.get(code, DEFAULT_CODE_MIN_ROLE)
                if ROLE_RANK[target_role] < ROLE_RANK[required]:
                    # 规范只限制"不得越级授予"，不禁止给低角色追加权限码，因此仅提示
                    violations.append(
                        _v(
                            "permission",
                            "TARGET_ROLE_TOO_LOW",
                            f"目标用户角色为 {target_role.value}，低于 {code} 的常规持有角色"
                            f"（{required.value}），请确认已写明使用场景与时长的必要性",
                            fatal=False,
                        )
                    )
    return violations


# ------------------------------ 规则 4：部署可行性 ------------------------------


def check_deploy_feasibility(
    drafts: list[dict[str, Any]], evidence: Evidence
) -> list[Violation]:
    violations: list[Violation] = []
    for index, draft in enumerate(drafts):
        if draft["type"] != "deploy":
            continue
        payload, invalid = _payload(draft, "deploy_feasibility")
        violations.extend(invalid)
        if payload is None:
            continue

        service = payload.get("service_name")
        env = payload.get("env")
        version = payload.get("version")
        items = evidence.deployment.get(index)
        if items is None:
            violations.append(
                _v("deploy_feasibility", "EVIDENCE_MISSING", "未取得部署记录，无法校验版本可部署性")
            )
            continue

        matched = next(
            (
                item
                for item in items
                if item.get("service_name") == service and item.get("env") == env
            ),
            None,
        )
        if matched is None:
            violations.append(
                _v(
                    "deploy_feasibility",
                    "DEPLOYMENT_NOT_FOUND",
                    f"{service}/{env} 没有部署记录，无法部署",
                )
            )
            continue

        available = list(matched.get("available_versions") or [])
        if version not in available:
            violations.append(
                _v(
                    "deploy_feasibility",
                    "VERSION_NOT_BUILDABLE",
                    f"版本 {version} 不在已构建版本清单中（可用：{available}）",
                )
            )
        if matched.get("status") == "deploying":
            violations.append(
                _v("deploy_feasibility", "DEPLOY_IN_PROGRESS", f"{service}/{env} 正在部署中")
            )

        if env == "prod":
            rollback = payload.get("rollback_version")
            if not rollback:
                violations.append(
                    _v("deploy_feasibility", "ROLLBACK_REQUIRED", "生产变更必须指定回滚版本")
                )
            elif rollback not in available:
                violations.append(
                    _v(
                        "deploy_feasibility",
                        "ROLLBACK_NOT_AVAILABLE",
                        f"回滚版本 {rollback} 不在已构建版本清单中",
                    )
                )
            elif rollback == version:
                violations.append(
                    _v(
                        "deploy_feasibility",
                        "ROLLBACK_EQUALS_VERSION",
                        "回滚版本与目标版本相同，无法用于回退",
                        fatal=False,
                    )
                )
    return violations


# ------------------------------ 规则 5：变更窗口 ------------------------------


def is_change_freeze_day(moment: date) -> bool:
    """每月最后一个工作日为变更冻结期（DC-001 §2.2）。"""
    last_day = calendar.monthrange(moment.year, moment.month)[1]
    cursor = date(moment.year, moment.month, last_day)
    while cursor.weekday() >= 5:
        cursor = cursor.replace(day=cursor.day - 1)
    return moment == cursor


def is_working_hours(moment: datetime) -> bool:
    return moment.weekday() < 5 and CHANGE_WINDOW_START <= moment.hour < CHANGE_WINDOW_END


def check_deploy_window(
    drafts: list[dict[str, Any]], now: datetime
) -> list[Violation]:
    if not any(draft["type"] == "deploy" for draft in drafts):
        return []
    violations: list[Violation] = []
    if is_change_freeze_day(now.date()):
        violations.append(
            _v("deploy_window", "CHANGE_FREEZE", f"{now:%Y-%m-%d} 为变更冻结期，不接受常规变更")
        )
    if not is_working_hours(now):
        violations.append(
            _v(
                "deploy_window",
                "OUT_OF_CHANGE_WINDOW",
                f"常规变更窗口为工作日 {CHANGE_WINDOW_START}:00-{CHANGE_WINDOW_END}:00，"
                f"当前为 {now:%Y-%m-%d %H:%M}",
            )
        )
    return violations


# ------------------------------ 规则 6：重复申请 ------------------------------


def check_duplicate(drafts: list[dict[str, Any]], evidence: Evidence) -> list[Violation]:
    violations: list[Violation] = []
    for index, draft in enumerate(drafts):
        hit = evidence.duplicate.get(index)
        if hit is None:
            continue
        violations.append(
            _v(
                "duplicate",
                "DUPLICATE_REQUEST",
                f"{draft['type']} 存在重复的未终结申请 {hit.get('request_no')}"
                f"（状态 {hit.get('status')}），请等待处理或调整申请内容",
            )
        )
    return violations


# ------------------------------ 风险分级与聚合 ------------------------------


def risk_level_of(drafts: list[dict[str, Any]]) -> int:
    level = 0
    for draft in drafts:
        payload = draft.get("payload") or {}
        if draft["type"] == "resource":
            level = max(level, RISK_RESOURCE)
        elif draft["type"] == "permission":
            codes = set(payload.get("codes") or [])
            risky = RISK_PERMISSION_HIGH if codes & HIGH_RISK_CODES else RISK_PERMISSION_NORMAL
            level = max(level, risky)
        elif draft["type"] == "deploy":
            env_level = RISK_DEPLOY_PROD if payload.get("env") == "prod" else RISK_DEPLOY_STAGING
            level = max(level, env_level)
    return level


def evaluate(
    *,
    drafts: list[dict[str, Any]],
    project: ProjectFacts | None,
    evidence: Evidence | None = None,
    now: datetime,
    cited_chunks: list[str] | None = None,
) -> dict[str, Any]:
    """执行全部规则并聚合出决策，返回可 JSON 序列化的策略报告。"""
    facts = evidence or Evidence()
    if not drafts:
        return {
            "decision": "deny",
            "risk_level": 0,
            "approval_required": False,
            "violations": [_v("project_scope", "NO_REQUEST_DRAFT", "未识别出可执行的申请")],
            "cited_chunks": cited_chunks or [],
            "rules": [{"rule": name, "status": "pass"} for name in RULE_NAMES],
            "evaluated_at": now.isoformat(),
        }

    violations: list[Violation] = []
    violations.extend(check_zone_env(drafts))
    violations.extend(check_project_scope(drafts, project))
    violations.extend(check_quota(drafts, facts))
    violations.extend(check_permission(drafts, project, facts))
    violations.extend(check_deploy_feasibility(drafts, facts))
    violations.extend(check_deploy_window(drafts, now))
    violations.extend(check_duplicate(drafts, facts))

    fatal = [item for item in violations if item["fatal"]]
    risk_level = risk_level_of(drafts)
    approval_required = True  # 资源/授权/变更三类规范均要求人工审批

    if fatal:
        decision = "deny"
    elif approval_required or risk_level >= 1:
        decision = "need_approval"
    else:
        decision = "allow"

    rules = []
    for name in RULE_NAMES:
        failed = any(item["rule"] == name and item["fatal"] for item in violations)
        warned = any(item["rule"] == name and not item["fatal"] for item in violations)
        rules.append({"rule": name, "status": "fail" if failed else ("warn" if warned else "pass")})

    return {
        "decision": decision,
        "risk_level": risk_level,
        "approval_required": approval_required,
        "violations": violations,
        "cited_chunks": cited_chunks or [],
        "rules": rules,
        "evaluated_at": now.isoformat(),
    }


def blocking_codes(report: dict[str, Any]) -> list[str]:
    """取报告中的阻断错误码，便于日志与对外错误说明。"""
    return [str(item["code"]) for item in report.get("violations", []) if item.get("fatal")]


def warning_codes(report: dict[str, Any]) -> list[str]:
    return [str(item["code"]) for item in report.get("violations", []) if not item.get("fatal")]
