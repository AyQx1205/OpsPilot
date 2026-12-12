"""配额计算服务。

已用量不落库，实时聚合已分配资源；判定逻辑保持为纯函数，便于单测。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.enums import ResourceType
from app.db.models.resources import ResourceQuota
from app.db.repositories.resources import QuotaRepository, ResourceRepository


@dataclass(frozen=True, slots=True)
class QuotaUsage:
    resource_type: ResourceType
    cpu_limit: Decimal
    memory_limit_gb: Decimal
    max_count: int
    used_cpu: Decimal
    used_memory_gb: Decimal
    used_count: int

    @property
    def remaining_cpu(self) -> Decimal:
        return self.cpu_limit - self.used_cpu

    @property
    def remaining_memory_gb(self) -> Decimal:
        return self.memory_limit_gb - self.used_memory_gb

    @property
    def remaining_count(self) -> int:
        return max(self.max_count - self.used_count, 0)


def build_usage(
    quota: ResourceQuota,
    *,
    used_cpu: Decimal,
    used_memory_gb: Decimal,
    used_count: int,
) -> QuotaUsage:
    return QuotaUsage(
        resource_type=quota.resource_type,
        cpu_limit=quota.cpu_limit,
        memory_limit_gb=quota.memory_limit_gb,
        max_count=quota.max_count,
        used_cpu=used_cpu,
        used_memory_gb=used_memory_gb,
        used_count=used_count,
    )


def evaluate_request(
    usage: QuotaUsage,
    *,
    cpu: Decimal | int = 0,
    memory_gb: Decimal | int = 0,
    count: int = 1,
) -> tuple[bool, list[str]]:
    """判断一次申请是否落在配额内，返回 (是否满足, 超限维度列表)。"""
    violations: list[str] = []
    if Decimal(str(cpu)) > usage.remaining_cpu:
        violations.append("cpu")
    if Decimal(str(memory_gb)) > usage.remaining_memory_gb:
        violations.append("memory_gb")
    if count > usage.remaining_count:
        violations.append("count")
    return (not violations, violations)


async def list_quota_usage(session: AsyncSession, project_id: int) -> list[QuotaUsage]:
    """返回项目下所有已配置资源类型的配额与实时用量。"""
    quotas = await QuotaRepository(session).list_by_project(project_id)
    resources = ResourceRepository(session)
    usages: list[QuotaUsage] = []
    for quota in quotas:
        used_cpu, used_memory, used_count = await resources.aggregate_allocated(
            project_id, quota.resource_type
        )
        usages.append(
            build_usage(
                quota,
                used_cpu=used_cpu,
                used_memory_gb=used_memory,
                used_count=used_count,
            )
        )
    return usages
