"""LLM 结构化输出的目标模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agent.state import Intent


class ExtractedRequest(BaseModel):
    """一条待申请事项。payload 的具体结构由 app.schemas.request_payload 校验。"""

    type: Literal["resource", "permission", "deploy"]
    payload: dict[str, Any] = Field(default_factory=dict)


class IntentExtraction(BaseModel):
    intent: Intent
    project_code: str | None = None
    requests: list[ExtractedRequest] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    note: str = ""
