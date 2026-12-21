"""B 端反馈提交、质量看板与审计处理 API 路由模块（M08）。

所属模块：M08 自反馈与知识缺口（API 路由层）
核心职责：
    - 提供 B 端内部问答反馈提交、近 7/30 天统计概览与知识缺口 Top-N、分页明细列表、
      以及仅限 `admin`/`editor` 角色的不可变审计详情溯源与处理状态流转接口。
核心对外导出：
    - `router`
"""

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_b_context, get_db, require_roles
from app.core.response import ApiResponse, PageData, ok
from app.core.security import RequestContext
from app.schemas.feedback import (
    FeedbackDetailResp,
    FeedbackHandleReq,
    FeedbackHandleResp,
    FeedbackListItem,
    FeedbackStatsResp,
    FeedbackSubmitReq,
    FeedbackSubmitResp,
)
from app.services.feedback_service import FeedbackService

router = APIRouter(prefix="/b/feedback", tags=["B-Feedback"])


@router.post("", response_model=ApiResponse[FeedbackSubmitResp])
async def b_submit_feedback(
    payload: FeedbackSubmitReq,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[FeedbackSubmitResp]:
    """B 端员工提交或修改对本人内部问答回答的反馈。"""
    data = await FeedbackService(db).submit_feedback(ctx, payload)
    return ok(data)


@router.get("/stats", response_model=ApiResponse[FeedbackStatsResp])
async def b_feedback_stats(
    days: int = Query(default=7, description="统计天数：7 或 30"),
    client_type: str | None = Query(default=None, description="可选端侧过滤：c_end | b_end"),
    gap_top_n: int = Query(default=10, ge=1, le=50, description="知识缺口 Top-N"),
    _ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[FeedbackStatsResp]:
    """B 端反馈统计概览与知识缺口 Top-N 看板接口（带 60s Redis 缓存）。"""
    data = await FeedbackService(db).get_stats(days=days, client_type=client_type, gap_top_n=gap_top_n)
    return ok(data)


@router.get("", response_model=ApiResponse[PageData[FeedbackListItem]])
async def b_list_feedbacks(
    status: str | None = Query(default=None),
    rating: str | None = Query(default=None),
    reason_tag: str | None = Query(default=None),
    client_type: str | None = Query(default=None),
    source_type: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[PageData[FeedbackListItem]]:
    """B 端分页查询反馈明细列表。"""
    data = await FeedbackService(db).list_feedbacks(
        status=status,
        rating=rating,
        reason_tag=reason_tag,
        client_type=client_type,
        source_type=source_type,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
    )
    return ok(data)


@router.get("/{feedback_id}", response_model=ApiResponse[FeedbackDetailResp])
async def b_get_feedback_detail(
    feedback_id: int,
    ctx: RequestContext = Depends(require_roles("admin", "editor")),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[FeedbackDetailResp]:
    """B 端反馈不可变审计详情溯源（仅限 `admin`/`editor`，自动写入 `feedback_audit_view` 审计日志）。"""
    data = await FeedbackService(db).get_feedback_detail(ctx, feedback_id)
    return ok(data)


@router.patch("/{feedback_id}/handle", response_model=ApiResponse[FeedbackHandleResp])
async def b_handle_feedback(
    feedback_id: int,
    payload: FeedbackHandleReq,
    ctx: RequestContext = Depends(require_roles("admin", "editor")),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[FeedbackHandleResp]:
    """B 端更新反馈处理状态并同事务写入 `feedback_handle` 审计日志（仅限 `admin`/`editor`）。"""
    data = await FeedbackService(db).handle_feedback(ctx, feedback_id, payload)
    return ok(data)
