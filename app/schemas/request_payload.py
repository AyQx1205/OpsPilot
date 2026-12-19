"""三类申请单的 payload 结构定义。

这是 `op_requests.payload` 的唯一契约：阶段二的表、阶段五的 MCP 工具、
阶段六的策略引擎都只消费这里的字段，不再新增。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

RequestTypeName = Literal["resource", "permission", "deploy"]

# 资源 zone 的规范格式（不做 zone 主数据表）：stg-1 / stg-2 / prd-1 ...
ZONE_PATTERN = r"^(?:stg|prd)-[0-9]{1,3}$"


class ResourcePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_type: Literal["vm", "db", "k8s_ns"] = "vm"
    cpu: int = Field(gt=0, le=128)
    memory_gb: int = Field(gt=0, le=1024)
    disk_gb: int = Field(default=100, gt=0, le=10000)
    count: int = Field(default=1, ge=1, le=5)
    env: Literal["staging", "prod"] = "staging"
    zone: str | None = Field(
        default=None, min_length=3, max_length=16, pattern=ZONE_PATTERN
    )

    @model_validator(mode="after")
    def _zone_matches_env(self) -> ResourcePayload:
        """zone 必须属于 env 对应的空间：staging→stg-、prod→prd-。"""
        if self.zone is None:
            return self
        expected_prefix = "prd-" if self.env == "prod" else "stg-"
        if not self.zone.startswith(expected_prefix):
            raise ValueError(
                f"env={self.env} 时 zone 必须以 {expected_prefix} 开头，实际为 {self.zone}"
            )
        return self


class PermissionPayload(BaseModel):
    """权限申请 payload。

    `codes` 表示无序的权限码集合：授权、校验、去重都不依赖顺序，
    因此在这里统一做 strip、去重、排序，保证相同权限集合得到相同指纹。
    """

    model_config = ConfigDict(extra="forbid")

    target_user: str = Field(min_length=1, max_length=64)
    codes: list[str] = Field(min_length=1)
    expires_at: datetime | None = None

    @field_validator("codes")
    @classmethod
    def _normalize_codes(cls, value: list[str]) -> list[str]:
        if any(not isinstance(code, str) for code in value):
            raise ValueError("codes 必须是字符串")
        normalized = {code.strip() for code in value if code.strip()}
        if not normalized:
            raise ValueError("codes 不能为空")
        return sorted(normalized)


class DeployPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_name: str = Field(min_length=1, max_length=64)
    env: Literal["staging", "prod"]
    version: str = Field(pattern=r"^v\d+\.\d+\.\d+$")
    rollback_version: str | None = Field(default=None, pattern=r"^v\d+\.\d+\.\d+$")


PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "resource": ResourcePayload,
    "permission": PermissionPayload,
    "deploy": DeployPayload,
}

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "resource": ("cpu", "memory_gb"),
    "permission": ("target_user", "codes"),
    "deploy": ("service_name", "env", "version"),
}

_EMPTY_VALUES: tuple[Any, ...] = (None, "", [], {})


def missing_required_fields(request_type: str, payload: dict[str, Any]) -> list[str]:
    """返回缺失必填字段，格式为 `type.field`，用于向用户追问。"""
    required = REQUIRED_FIELDS.get(request_type, ())
    return [
        f"{request_type}.{name}"
        for name in required
        if payload.get(name) in _EMPTY_VALUES
    ]


def validate_payload(request_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """强校验并归一化 payload；不合法时抛 pydantic.ValidationError。"""
    model = PAYLOAD_MODELS.get(request_type)
    if model is None:
        raise ValidationError.from_exception_data(
            title=request_type,
            line_errors=[
                {
                    "type": "value_error",
                    "loc": ("type",),
                    "input": request_type,
                    "ctx": {"error": f"未知申请类型 {request_type}"},
                }
            ],
        )
    return model.model_validate(payload).model_dump(mode="json")
