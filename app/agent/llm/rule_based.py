"""确定性规则实现的 LLM。

用途有两个：
1. 测试与评测的默认实现：无网络、无费用、结果可复现。
2. 真实模型结构化输出连续失败时的降级路径。

因此它必须与 `OpenAICompatClient` 返回完全相同的 Pydantic 模型。
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime
from typing import Any

from app.agent.llm.base import LLMStructuredError
from app.agent.llm.extraction import ExtractedRequest, IntentExtraction
from app.agent.state import Intent
from app.core import clock

PROJECT_PATTERN = re.compile(r"项目\s*([A-Za-z0-9]{1,8}|[甲乙丙丁])")
PERMISSION_TARGET_PATTERN = re.compile(
    r"给\s*([A-Za-z0-9_\u4e00-\u9fa5]{1,32}?)\s*(?:开通|授权|授予|添加)"
)
CPU_PATTERN = re.compile(r"(\d{1,3})\s*(?:核|v?cpu)", re.IGNORECASE)
MEMORY_PATTERN = re.compile(r"(\d{1,4})\s*[gG](?:[bB])?")
DISK_PATTERN = re.compile(r"(\d{1,5})\s*[gG][bB]?\s*(?:磁盘|硬盘|存储)")
COUNT_PATTERN = re.compile(r"(\d{1,2})\s*台")
VERSION_PATTERN = re.compile(r"[vV]?(\d+\.\d+\.\d+)")
ROLLBACK_PATTERN = re.compile(r"(?:回滚|rollback)[^\d]{0,6}[vV]?(\d+\.\d+\.\d+)", re.IGNORECASE)
SERVICE_PATTERN = re.compile(r"([a-z][a-z0-9]*(?:-[a-z0-9]+)*-(?:service|api|web))", re.IGNORECASE)
QUERY_KEYWORDS = ("查询", "查看", "有哪些", "列出", "是什么")
PROJECT_ALIASES = {"甲": "proj-a", "乙": "proj-b", "丙": "proj-c"}
PERMISSION_CODE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("部署", "发布"), "deploy.trigger"),
    (("访问",), "resource.access"),
    (("查看", "只读"), "resource.view"),
    (("申请", "提交"), "resource.request"),
)


def _normalize_project(token: str | None) -> str | None:
    if not token:
        return None
    value = token.strip()
    if value in PROJECT_ALIASES:
        return PROJECT_ALIASES[value]
    lowered = value.lower()
    if lowered.startswith("proj-"):
        return lowered
    if lowered in {"a", "b", "c"}:
        return f"proj-{lowered}"
    return None


def _detect_env(text: str) -> str:
    lowered = text.lower()
    if "生产" in text or "prod" in lowered or "prd" in lowered:
        return "prod"
    return "staging"


def _detect_resource_type(text: str) -> str:
    if "数据库" in text or "db" in text.lower():
        return "db"
    if "命名空间" in text or "namespace" in text.lower() or "k8s" in text.lower():
        return "k8s_ns"
    return "vm"


def _detect_permission_codes(text: str) -> list[str]:
    codes: list[str] = []
    for keywords, code in PERMISSION_CODE_RULES:
        if any(keyword in text for keyword in keywords) and code not in codes:
            codes.append(code)
    return codes or ["resource.access"]


def _end_of_month(moment: datetime) -> datetime:
    last_day = calendar.monthrange(moment.year, moment.month)[1]
    return datetime(moment.year, moment.month, last_day, 23, 59, 59, tzinfo=UTC)


def _detect_expiry(text: str, now: datetime) -> datetime | None:
    if "月底" in text:
        return _end_of_month(now)
    return None


def _extract_numbers(text: str) -> tuple[int | None, int | None, int | None]:
    """返回 (cpu, memory_gb, disk_gb)，避免把磁盘容量误当内存。"""
    remaining = text
    disk_gb: int | None = None
    disk_match = DISK_PATTERN.search(remaining)
    if disk_match:
        disk_gb = int(disk_match.group(1))
        remaining = remaining.replace(disk_match.group(0), " ")

    cpu: int | None = None
    cpu_match = CPU_PATTERN.search(remaining)
    if cpu_match:
        cpu = int(cpu_match.group(1))

    memory_gb: int | None = None
    memory_match = MEMORY_PATTERN.search(remaining)
    if memory_match:
        memory_gb = int(memory_match.group(1))
    return cpu, memory_gb, disk_gb


def _build_resource_payload(text: str) -> dict[str, Any]:
    cpu, memory_gb, disk_gb = _extract_numbers(text)
    count_match = COUNT_PATTERN.search(text)
    payload: dict[str, Any] = {
        "resource_type": _detect_resource_type(text),
        "env": _detect_env(text),
        "count": int(count_match.group(1)) if count_match else 1,
    }
    if cpu is not None:
        payload["cpu"] = cpu
    if memory_gb is not None:
        payload["memory_gb"] = memory_gb
    if disk_gb is not None:
        payload["disk_gb"] = disk_gb
    return payload


def _build_permission_payload(text: str, now: datetime) -> dict[str, Any]:
    target_match = PERMISSION_TARGET_PATTERN.search(text)
    payload: dict[str, Any] = {"codes": _detect_permission_codes(text)}
    if target_match:
        payload["target_user"] = target_match.group(1).strip()
    expires_at = _detect_expiry(text, now)
    if expires_at is not None:
        payload["expires_at"] = expires_at.isoformat()
    return payload


def _build_deploy_payload(text: str) -> dict[str, Any]:
    payload: dict[str, Any] = {"env": _detect_env(text)}
    service_match = SERVICE_PATTERN.search(text)
    if service_match:
        payload["service_name"] = service_match.group(1).lower()

    rollback_match = ROLLBACK_PATTERN.search(text)
    if rollback_match:
        payload["rollback_version"] = f"v{rollback_match.group(1)}"
        version_source = text.replace(rollback_match.group(0), " ")
    else:
        version_source = text

    version_match = VERSION_PATTERN.search(version_source)
    if version_match:
        payload["version"] = f"v{version_match.group(1)}"
    return payload


def _pick_intent(types: list[str], text: str) -> tuple[Intent, float]:
    unique = list(dict.fromkeys(types))
    if len(unique) > 1:
        return "mixed_request", 0.9
    if len(unique) == 1:
        mapping: dict[str, Intent] = {
            "resource": "resource_request",
            "permission": "permission_request",
            "deploy": "deploy_request",
        }
        return mapping[unique[0]], 0.9
    if any(keyword in text for keyword in QUERY_KEYWORDS):
        return "query", 0.5
    return "unknown", 0.2


class RuleBasedLLM:
    """关键词 + 正则的确定性实现。"""

    async def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[Any],
        temperature: float = 0.0,
    ) -> Any:
        if schema is not IntentExtraction:
            raise LLMStructuredError(f"规则实现不支持 schema={getattr(schema, '__name__', schema)}")
        return self.extract(user)

    def extract(self, text: str) -> IntentExtraction:
        content = text.strip()
        now = clock.now()
        drafts: list[ExtractedRequest] = []

        is_permission = any(keyword in content for keyword in ("开通", "授权", "授予")) or (
            "权限" in content and "申请" not in content
        )
        # "部署权限" 属于授权语义，不能当成部署变更
        is_deploy = ("部署" in content and not is_permission) or "上线" in content
        is_resource = any(
            keyword in content for keyword in ("申请", "服务器", "虚拟机", "台", "核")
        )

        if is_deploy:
            drafts.append(ExtractedRequest(type="deploy", payload=_build_deploy_payload(content)))
        if is_resource:
            drafts.append(
                ExtractedRequest(type="resource", payload=_build_resource_payload(content))
            )
        if is_permission:
            drafts.append(
                ExtractedRequest(type="permission", payload=_build_permission_payload(content, now))
            )

        intent, confidence = _pick_intent([draft.type for draft in drafts], content)
        project_match = PROJECT_PATTERN.search(content)
        return IntentExtraction(
            intent=intent,
            project_code=_normalize_project(project_match.group(1) if project_match else None),
            requests=drafts,
            confidence=confidence,
            note=f"rule-based: types={[draft.type for draft in drafts]}",
        )
