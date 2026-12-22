"""API v1 汇总路由注册模块。

所属模块：Phase 0 公共基础（API 路由装配层）
核心职责：
    统一承载 `/api/v1` 前缀下的 C 端（`/c/*`）、B 端（`/b/*`）及公共（`/common/*`）子路由，
    确保全站路由前缀严格遵循红线 4 接口契约。
核心对外导出：
    - api_v1_router: 挂载到 FastAPI 主应用的 v1 根路由器
"""

from fastapi import APIRouter

from app.api.v1 import (
    b_auth,
    b_chat,
    b_dict,
    b_docs,
    b_feedback,
    b_maintenance,
    b_users,
    c_chat,
    c_dict,
    c_feedback,
    common_images,
)

# 严格锁定 /api/v1 前缀（红线 4），后续各业务模块仅在此聚合挂载，禁止绕过根路由私自注册
api_v1_router = APIRouter(prefix="/api/v1")

for router in (
    b_auth.router,
    b_users.router,
    b_dict.router,
    b_docs.router,
    b_maintenance.router,
    b_chat.router,
    b_feedback.router,
    c_dict.router,
    c_chat.router,
    c_feedback.router,
    common_images.router,
):
    api_v1_router.include_router(router)
