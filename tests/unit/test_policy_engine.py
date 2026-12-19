"""策略引擎单测：六条规则、风险分级与 fail-closed 聚合。

全部为纯函数调用，不连数据库、不连 MCP。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.services.policy_engine import (
    Evidence,
    ProjectFacts,
    blocking_codes,
    evaluate,
    is_change_freeze_day,
    warning_codes,
)

TZ = ZoneInfo("Asia/Shanghai")
# 2026-12-15 是周二，10:30 落在常规变更窗口内
NOW = datetime(2026, 12, 15, 10, 30, tzinfo=TZ)
SATURDAY = datetime(2026, 12, 19, 12, 0, tzinfo=TZ)
FREEZE_DAY = datetime(2026, 12, 31, 11, 0, tzinfo=TZ)  # 当月最后一个工作日


def resource_draft(
    *, cpu: int = 4, memory_gb: int = 8, count: int = 1, env: str = "staging"
) -> dict[str, Any]:
    return {
        "type": "resource",
        "payload": {
            "resource_type": "vm",
            "cpu": cpu,
            "memory_gb": memory_gb,
            "disk_gb": 100,
            "count": count,
            "env": env,
        },
        "depends_on_index": None,
    }


def permission_draft(
    *, target: str = "erin", codes: tuple[str, ...] = ("resource.access",), expires_at: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"target_user": target, "codes": list(codes)}
    if expires_at:
        payload["expires_at"] = expires_at
    return {"type": "permission", "payload": payload, "depends_on_index": None}


def deploy_draft(
    *,
    service: str = "order-service",
    env: str = "staging",
    version: str = "v1.4.2",
    rollback: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"service_name": service, "env": env, "version": version}
    if rollback:
        payload["rollback_version"] = rollback
    return {"type": "deploy", "payload": payload, "depends_on_index": None}


def facts(*, env: str = "staging", role: str | None = "developer") -> ProjectFacts:
    return ProjectFacts(
        project_id=1, code="proj-a", env=env, owner_id=1, actor_role=role
    )


def quota_evidence(
    index: int = 0,
    *,
    fits: bool = True,
    remaining: dict[str, float] | None = None,
) -> Evidence:
    return Evidence(
        quota={
            index: {
                "fits": fits,
                "remaining": remaining or {"cpu": 8.0, "memory_gb": 16.0, "count": 4},
            }
        }
    )


def deploy_evidence(
    index: int = 0,
    *,
    env: str = "staging",
    versions: tuple[str, ...] = ("v1.4.0", "v1.4.1", "v1.4.2"),
    status: str = "idle",
) -> Evidence:
    return Evidence(
        deployment={
            index: [
                {
                    "service_name": "order-service",
                    "env": env,
                    "available_versions": list(versions),
                    "status": status,
                }
            ]
        }
    )


def members_evidence(
    index: int = 0, *, role: str = "developer", username: str = "erin"
) -> Evidence:
    return Evidence(members={index: [{"user_id": 5, "username": username, "role": role}]})


def test_resource_request_requires_approval_with_risk_two() -> None:
    report = evaluate(
        drafts=[resource_draft()],
        project=facts(),
        evidence=quota_evidence(),
        now=NOW,
    )
    assert report["decision"] == "need_approval"
    assert report["risk_level"] == 2
    assert report["approval_required"] is True
    assert blocking_codes(report) == []
    assert {item["rule"] for item in report["rules"]} == {
        "zone_env",
        "project_scope",
        "quota",
        "permission",
        "deploy_feasibility",
        "deploy_window",
        "duplicate",
    }


def test_no_draft_is_denied() -> None:
    report = evaluate(drafts=[], project=facts(), evidence=Evidence(), now=NOW)
    assert report["decision"] == "deny"
    assert blocking_codes(report) == ["NO_REQUEST_DRAFT"]


def test_non_member_is_denied() -> None:
    report = evaluate(
        drafts=[resource_draft()],
        project=facts(role=None),
        evidence=quota_evidence(),
        now=NOW,
    )
    assert blocking_codes(report) == ["NOT_PROJECT_MEMBER"]


def test_missing_project_is_denied() -> None:
    report = evaluate(drafts=[resource_draft()], project=None, evidence=Evidence(), now=NOW)
    assert "PROJECT_NOT_FOUND" in blocking_codes(report)


def test_viewer_cannot_request_resource() -> None:
    report = evaluate(
        drafts=[resource_draft()],
        project=facts(role="viewer"),
        evidence=quota_evidence(),
        now=NOW,
    )
    assert report["decision"] == "deny"
    assert "ROLE_NOT_ALLOWED" in blocking_codes(report)


def test_prod_resource_is_denied() -> None:
    report = evaluate(
        drafts=[resource_draft(env="prod")],
        project=facts(),
        evidence=quota_evidence(),
        now=NOW,
    )
    assert "PROD_RESOURCE_NEEDS_REVIEW" in blocking_codes(report)


def test_quota_exceeded_blocks() -> None:
    report = evaluate(
        drafts=[resource_draft(cpu=16, memory_gb=32)],
        project=facts(),
        evidence=quota_evidence(remaining={"cpu": 4.0, "memory_gb": 8.0, "count": 4}),
        now=NOW,
    )
    assert "QUOTA_EXCEEDED" in blocking_codes(report)


def test_missing_quota_evidence_is_fail_closed() -> None:
    report = evaluate(drafts=[resource_draft()], project=facts(), evidence=Evidence(), now=NOW)
    assert blocking_codes(report) == ["EVIDENCE_MISSING"]


def test_count_limit_blocks() -> None:
    report = evaluate(
        drafts=[resource_draft(count=5)],
        project=facts(),
        evidence=quota_evidence(),
        now=NOW,
    )
    assert "COUNT_EXCEEDS_LIMIT" in blocking_codes(report)


def test_developer_cannot_grant_deploy_trigger() -> None:
    report = evaluate(
        drafts=[permission_draft(codes=("deploy.trigger",))],
        project=facts(role="developer"),
        evidence=members_evidence(),
        now=NOW,
    )
    assert "ESCALATION_FORBIDDEN" in blocking_codes(report)


def test_target_not_member_blocks() -> None:
    report = evaluate(
        drafts=[permission_draft(target="carol")],
        project=facts(role="owner"),
        evidence=members_evidence(username="erin"),
        now=NOW,
    )
    assert blocking_codes(report) == ["TARGET_NOT_MEMBER"]


def test_target_role_too_low_is_a_warning() -> None:
    report = evaluate(
        drafts=[permission_draft(codes=("deploy.trigger",))],
        project=facts(role="owner"),
        evidence=members_evidence(role="viewer"),
        now=NOW,
    )
    assert "TARGET_ROLE_TOO_LOW" in warning_codes(report)
    assert report["decision"] == "need_approval"


def test_high_risk_code_without_expiry_is_a_warning() -> None:
    report = evaluate(
        drafts=[permission_draft(codes=("deploy.trigger",))],
        project=facts(role="owner"),
        evidence=members_evidence(role="maintainer"),
        now=NOW,
    )
    assert report["decision"] == "need_approval"
    assert blocking_codes(report) == []
    assert "HIGH_RISK_EXPIRY_MISSING" in warning_codes(report)
    assert report["risk_level"] == 2


def test_staging_deploy_in_window_passes() -> None:
    report = evaluate(
        drafts=[deploy_draft()],
        project=facts(),
        evidence=deploy_evidence(),
        now=NOW,
    )
    assert report["decision"] == "need_approval"
    assert report["risk_level"] == 2
    assert blocking_codes(report) == []


def test_prod_deploy_without_rollback_is_denied() -> None:
    report = evaluate(
        drafts=[deploy_draft(env="prod", version="v1.4.1")],
        project=facts(env="prod", role="maintainer"),
        evidence=deploy_evidence(env="prod", versions=("v1.4.0", "v1.4.1")),
        now=NOW,
    )
    assert "ROLLBACK_REQUIRED" in blocking_codes(report)


def test_prod_deploy_with_rollback_is_high_risk() -> None:
    report = evaluate(
        drafts=[deploy_draft(env="prod", version="v1.4.1", rollback="v1.4.0")],
        project=facts(env="prod", role="maintainer"),
        evidence=deploy_evidence(env="prod", versions=("v1.4.0", "v1.4.1")),
        now=NOW,
    )
    assert report["decision"] == "need_approval"
    assert report["risk_level"] == 3
    assert blocking_codes(report) == []


def test_unbuilt_version_blocks() -> None:
    report = evaluate(
        drafts=[deploy_draft(version="v9.9.9")],
        project=facts(),
        evidence=deploy_evidence(),
        now=NOW,
    )
    assert "VERSION_NOT_BUILDABLE" in blocking_codes(report)


def test_deploy_outside_window_is_denied() -> None:
    report = evaluate(
        drafts=[deploy_draft()],
        project=facts(),
        evidence=deploy_evidence(),
        now=SATURDAY,
    )
    assert "OUT_OF_CHANGE_WINDOW" in blocking_codes(report)


def test_deploy_on_freeze_day_is_denied() -> None:
    assert is_change_freeze_day(FREEZE_DAY.date())
    report = evaluate(
        drafts=[deploy_draft()],
        project=facts(),
        evidence=deploy_evidence(),
        now=FREEZE_DAY,
    )
    assert "CHANGE_FREEZE" in blocking_codes(report)


def test_duplicate_request_blocks() -> None:
    evidence = quota_evidence()
    evidence.duplicate[0] = {"request_no": "REQ-20261215-0001", "status": "pending_approval"}
    report = evaluate(
        drafts=[resource_draft()], project=facts(), evidence=evidence, now=NOW
    )
    assert "DUPLICATE_REQUEST" in blocking_codes(report)


def test_invalid_payload_is_rejected_not_crashed() -> None:
    broken = {"type": "resource", "payload": {"cpu": -1}, "depends_on_index": None}
    report = evaluate(
        drafts=[broken], project=facts(), evidence=quota_evidence(), now=NOW
    )
    assert report["decision"] == "deny"
    assert "INVALID_PAYLOAD" in blocking_codes(report)


def test_unsupported_type_is_rejected() -> None:
    report = evaluate(
        drafts=[{"type": "unknown", "payload": {}, "depends_on_index": None}],
        project=facts(),
        evidence=Evidence(),
        now=NOW,
    )
    assert "UNSUPPORTED_REQUEST_TYPE" in blocking_codes(report)
