"""C 端游客问答反馈 API 路由模块（M08）。

所属模块：M08 自反馈与知识缺口（API 路由层）
核心职责：
    - 提供 C 端免登录反馈提交/修改接口 `POST /api/v1/c/feedback`，
      强校验消息归属于当前匿名访客凭证 `ctx.visitor_id`（支持同一访客多会话反馈，D2）。
核心对外导出：
    - `router`
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_c_context, get_db
from app.core.response import ApiResponse, ok
from app.core.security import RequestContext
from app.schemas.feedback import FeedbackSubmitReq, FeedbackSubmitResp
from app.services.feedback_service import FeedbackService

router = APIRouter(prefix="/c/feedback", tags=["C-Feedback"])


@router.post("", response_model=ApiResponse[FeedbackSubmitResp])
async def c_submit_feedback(
    payload: FeedbackSubmitReq,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[FeedbackSubmitResp]:
    """C 端提交或幂等修改对某条助手回答的点赞/点踩反馈。"""
    data = await FeedbackService(db).submit_feedback(ctx, payload)
    return ok(data)
