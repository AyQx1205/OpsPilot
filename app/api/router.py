"""路由汇总。新增业务路由时在此登记。"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import admin, approvals, catalog, health, requests, tasks
from app.core.config import Settings


def build_api_router(settings: Settings) -> APIRouter:
    router = APIRouter()
    # 探针挂在根路径，便于容器与负载均衡直接访问
    router.include_router(health.router)
    # 业务接口统一前缀
    router.include_router(health.meta_router, prefix=settings.api_prefix)
    router.include_router(catalog.router, prefix=settings.api_prefix)
    # 模拟管理接口默认关闭：关闭时完全不注册，请求 404 且不进入 OpenAPI
    if settings.demo_admin_enabled:
        router.include_router(admin.router, prefix=settings.api_prefix)
    router.include_router(tasks.router, prefix=settings.api_prefix)
    router.include_router(requests.router, prefix=settings.api_prefix)
    router.include_router(approvals.router, prefix=settings.api_prefix)
    return router
