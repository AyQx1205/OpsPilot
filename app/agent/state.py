"""LangGraph 状态定义。

约束：
1. 所有字段必须可 JSON 序列化（checkpointer 要求），不存 ORM 对象。
2. `step_results` 与 `errors` 用 `operator.add` 累加，便于回放；
   其余字段一律覆盖写。
3. 状态里不放完整检索正文与工具原始响应，只放截断后的摘要，避免 checkpoint 膨胀。
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

Intent = Literal[
    "resource_request",
    "permission_request",
    "deploy_request",
    "mixed_request",
    "query",
    "unknown",
]
Decision = Literal["allow", "need_approval", "deny"]


class RequestDraft(TypedDict):
    type: str  # resource | permission | deploy
    payload: dict[str, Any]
    depends_on_index: int | None


class Violation(TypedDict):
    rule: str
    code: str
    message: str
    fatal: bool


class PolicyResult(TypedDict):
    decision: Decision
    risk_level: int
    approval_required: bool
    violations: list[Violation]
    cited_chunks: list[str]
    rules: list[dict[str, Any]]
    evaluated_at: str


class StepResult(TypedDict):
    step_no: int
    tool: str
    ok: bool
    idempotency_key: str
    data: dict[str, Any] | None
    error: dict[str, Any] | None


class OpsState(TypedDict, total=False):
    # 任务与身份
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
    knowledge: list[dict[str, Any]]
    tool_context: dict[str, Any]
    # 判定与申请
    policy: PolicyResult
    request_ids: list[int]
    request_nos: list[str]
    approval_ids: list[int]
    # 审批与执行
    approval: dict[str, Any]
    execution_plan: list[dict[str, Any]]
    step_results: Annotated[list[StepResult], operator.add]
    verified: bool
    attempt: int
    abort_reason: dict[str, Any] | None
    # 收尾
    status: str
    final_answer: str
    errors: Annotated[list[dict[str, Any]], operator.add]
