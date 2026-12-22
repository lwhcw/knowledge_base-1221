"""M03 知识库维护路由，导出管理员专用的任务提交与报告读取接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.deps import require_roles
from app.core.response import ApiResponse, ok
from app.core.security import RequestContext
from app.schemas.maintenance import MaintenanceRequest, Operation, Report
from app.services.maintenance_service import read_report, submit

router = APIRouter(prefix="/b/maintenance", tags=["B端-知识库维护"])
Admin = Annotated[RequestContext, Depends(require_roles("admin"))]


@router.post("/{operation}", response_model=ApiResponse[Report])
async def start_maintenance(operation: Operation, body: MaintenanceRequest, ctx: Admin):
    """校验实时管理员权限与选中范围，记录审计并返回异步任务信息。"""
    return ok(await submit(operation, body, ctx))


@router.get("/{operation}", response_model=ApiResponse[Report | None])
async def maintenance_report(
    operation: Operation,
    ctx: Admin,
    job_id: Annotated[str | None, Query(pattern="^[0-9a-f]{32}$")] = None,
):
    """读取指定或最近一次任务，报告已过期时返回空值。"""
    return ok(await read_report(operation, job_id))
