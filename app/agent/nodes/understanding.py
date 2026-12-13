"""理解阶段的节点：prepare / understand / validate / clarify。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from langgraph.types import interrupt

from app.agent.llm.base import LLMClient
from app.agent.llm.extraction import IntentExtraction
from app.agent.prompts.intent import INTENT_SYSTEM_PROMPT, build_intent_user_prompt
from app.agent.state import OpsState, RequestDraft
from app.schemas.request_payload import missing_required_fields

logger = logging.getLogger(__name__)

# 目前数据模型只支持"给某个具体成员授权"，群组语义统一转成追问
GROUP_TARGET_MARKERS = ("组成员", "所有成员", "全员", "项目组")

# 每个字段归属于哪种申请类型，避免把 target_user 填到资源申请上
FIELD_OWNER: dict[str, str] = {
    "resource_type": "resource",
    "cpu": "resource",
    "memory_gb": "resource",
    "disk_gb": "resource",
    "count": "resource",
    "target_user": "permission",
    "codes": "permission",
    "expires_at": "permission",
    "service_name": "deploy",
    "version": "deploy",
    "rollback_version": "deploy",
}

FIELD_QUESTIONS: dict[str, str] = {
    "project.code": "请提供项目编码（如 proj-a）",
    "resource.cpu": "请提供 CPU 核数",
    "resource.memory_gb": "请提供内存大小（GB）",
    "permission.target_user": "请指定要授权的具体成员账号（如 carol）",
    "permission.codes": "请说明要授予的权限码",
    "deploy.service_name": "请提供服务名",
    "deploy.env": "请说明目标环境（staging 或 prod）",
    "deploy.version": "请提供要部署的版本号（如 v1.4.2）",
}

NodeFn = Callable[[OpsState], Coroutine[Any, Any, dict[str, Any]]]


def _needs_value(field: str, value: Any) -> bool:
    """判断某个字段是否仍需要被补充（空值或"项目组成员"这类无法直接落库的占位）。"""
    if value in (None, "", [], {}):
        return True
    return (
        field == "target_user"
        and isinstance(value, str)
        and any(marker in value for marker in GROUP_TARGET_MARKERS)
    )


def compute_missing_fields(
    drafts: list[RequestDraft], slots: dict[str, Any], project_id: int | None = None
) -> list[str]:
    """纯函数：计算还缺哪些参数，格式为 `type.field`。"""
    missing: list[str] = []
    if drafts and project_id is None and not slots.get("project_code"):
        missing.append("project.code")
    for draft in drafts:
        missing.extend(missing_required_fields(draft["type"], draft["payload"]))
        target = draft["payload"].get("target_user")
        if (
            draft["type"] == "permission"
            and isinstance(target, str)
            and any(marker in target for marker in GROUP_TARGET_MARKERS)
        ):
            missing.append("permission.target_user")
    return list(dict.fromkeys(missing))


def build_question(missing_fields: list[str]) -> str:
    if not missing_fields:
        return ""
    questions = [FIELD_QUESTIONS.get(field, f"请补充 {field}") for field in missing_fields]
    return "；".join(questions)


def _pick_draft_index(
    drafts: list[RequestDraft], field: str, owner: str | None
) -> int | None:
    for index, draft in enumerate(drafts):
        if owner is not None and draft["type"] != owner:
            continue
        if _needs_value(field, draft["payload"].get(field)):
            return index
    return None


PROJECT_CODE_KEYS: tuple[str, ...] = ("project_code", "project.code", "code")


def extract_project_code(values: dict[str, Any]) -> str | None:
    """把澄清回答里的项目编码归一化，兼容用户/前端常见的三种键名。"""
    for key in PROJECT_CODE_KEYS:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def merge_clarification_slots(
    slots: dict[str, Any], values: dict[str, Any]
) -> dict[str, Any]:
    """把项目编码等需求写入 slots；项目编码不进申请草稿 payload。"""
    merged = dict(slots)
    code = extract_project_code(values)
    if code is not None:
        merged["project_code"] = code
    return merged


def merge_clarification(
    drafts: list[RequestDraft], values: dict[str, Any]
) -> list[RequestDraft]:
    """把用户补充的值填进对应类型的申请草稿。

    支持两种键：`target_user` 与带类型前缀的 `permission.target_user`。
    """
    merged: list[RequestDraft] = [
        {
            "type": draft["type"],
            "payload": dict(draft["payload"]),
            "depends_on_index": draft.get("depends_on_index"),
        }
        for draft in drafts
    ]
    for raw_key, value in values.items():
        if "." in raw_key:
            prefix, field = raw_key.split(".", 1)
            owner = prefix if prefix in {"resource", "permission", "deploy"} else None
        else:
            field = raw_key
            owner = None
        if field in {"project_code", "project_id", "code"}:
            continue
        owner = owner or FIELD_OWNER.get(field)
        index = _pick_draft_index(merged, field, owner)
        if index is not None:
            merged[index]["payload"][field] = value
    return merged


def _extract_values(answer: Any) -> dict[str, Any]:
    if not isinstance(answer, dict):
        return {}
    nested = answer.get("values")
    if isinstance(nested, dict):
        return nested
    return answer


async def prepare(state: OpsState) -> dict[str, Any]:
    """初始化本轮运行的计数器，保证恢复执行时状态可续。"""
    return {
        "status": "running",
        "clarify_rounds": state.get("clarify_rounds", 0),
        "attempt": state.get("attempt", 0),
        "slots": state.get("slots", {}),
        "errors": [],
    }


def make_understand(llm: LLMClient) -> NodeFn:
    async def understand(state: OpsState) -> dict[str, Any]:
        raw_input = state.get("raw_input", "")
        extraction = await llm.structured(
            system=INTENT_SYSTEM_PROMPT,
            user=build_intent_user_prompt(raw_input, state.get("slots")),
            schema=IntentExtraction,
        )
        drafts: list[RequestDraft] = [
            {
                "type": item.type,
                "payload": dict(item.payload),
                "depends_on_index": None,
            }
            for item in extraction.requests
        ]
        slots = dict(state.get("slots", {}))
        if extraction.project_code:
            slots["project_code"] = extraction.project_code
        logger.info(
            "agent.understand",
            extra={"event": "understand", "task_id": state.get("task_id")},
        )
        return {
            "intent": extraction.intent,
            "drafts": drafts,
            "slots": slots,
            "missing_fields": compute_missing_fields(
                drafts, slots, state.get("project_id")
            ),
        }

    return understand


async def validate(state: OpsState) -> dict[str, Any]:
    """纯代码校验：不调用 LLM，只判断参数是否齐全。"""
    drafts = state.get("drafts", [])
    return {
        "missing_fields": compute_missing_fields(
            drafts, state.get("slots", {}), state.get("project_id")
        )
    }


async def clarify(state: OpsState) -> dict[str, Any]:
    """向用户追问缺失参数。

    interrupt 之前的代码在恢复时会重跑，因此这里必须无副作用。
    """
    round_no = state.get("clarify_rounds", 0) + 1
    missing = state.get("missing_fields", [])
    answer = interrupt(
        {
            "type": "clarify",
            "round": round_no,
            "missing_fields": missing,
            "question": build_question(missing),
            "current": dict(state.get("slots", {})),
        }
    )
    values = _extract_values(answer)
    drafts = merge_clarification(state.get("drafts", []), values)
    slots = merge_clarification_slots(dict(state.get("slots", {})), values)
    return {
        "drafts": drafts,
        "slots": slots,
        "missing_fields": compute_missing_fields(drafts, slots, state.get("project_id")),
        "clarify_rounds": round_no,
    }
