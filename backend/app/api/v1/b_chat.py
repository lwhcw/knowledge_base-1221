"""B 端内部掌柜问答与会话管理 API 路由模块（M05 + M06）。

所属模块：M05 智能问答引擎 + M06 会话与记忆（API 路由层）
核心职责：
    - 提供 B 端 JWT 鉴权 SSE 流式问答 `POST /api/v1/b/chat/completions`，
      支持通过 `visibility_filter` 在自身权限范围内收窄视角（如 `public` 模拟 C 端）。
    - 提供 B 端会话 CRUD、清空/软删、历史消息查询（D3 实时引用核验）与单条引用溯源详情接口，
      全链路强校验 `user_id` 归属。
核心对外导出：
    - `router`
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_b_context, get_db
from app.core.response import ApiResponse, PageData, ok
from app.core.security import RequestContext
from app.schemas.chat import BChatRequest
from app.schemas.session import (
    CitationDetailResp,
    MessageItemResp,
    SessionCreateReq,
    SessionItemResp,
    SessionPatchReq,
)
from app.services.qa_service import QAService
from app.services.session_service import SessionService

router = APIRouter(prefix="/b/chat", tags=["B-Chat"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.post("/completions")
async def b_chat_completions(
    payload: BChatRequest,
    request: Request,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """B 端内部 SSE 流式问答入口（支持 `visibility_filter` 收窄视角，建流前校验会话归属）。"""
    qa_service = QAService(db)
    prepared = await qa_service.prepare_context(ctx, payload)
    return StreamingResponse(
        qa_service.stream_answer(ctx, payload, prepared, request=request),
        media_type="text/event-stream; charset=utf-8",
        headers=_SSE_HEADERS,
    )


@router.post("/sessions", response_model=ApiResponse[SessionItemResp])
async def b_create_session(
    payload: SessionCreateReq | None = None,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[SessionItemResp]:
    """B 端新建内部问答会话。"""
    data = await SessionService(db).create_session(ctx, payload or SessionCreateReq())
    return ok(data)


@router.get("/sessions", response_model=ApiResponse[PageData[SessionItemResp]])
async def b_list_sessions(
    keyword: str | None = Query(default=None, description="可选会话标题关键词"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[PageData[SessionItemResp]]:
    """B 端分页查询当前员工名下的会话列表。"""
    data = await SessionService(db).list_b_sessions(ctx, keyword=keyword, page=page, page_size=page_size)
    return ok(data)


@router.patch("/sessions/{session_id}", response_model=ApiResponse[SessionItemResp])
async def b_patch_session(
    session_id: str,
    payload: SessionPatchReq,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[SessionItemResp]:
    """B 端修改会话标题或默认筛选条件。"""
    data = await SessionService(db).patch_session(session_id, ctx, payload)
    return ok(data)


@router.post("/sessions/{session_id}/clear", response_model=ApiResponse[dict])
async def b_clear_session(
    session_id: str,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[dict]:
    """B 端清空会话历史（仅写 `cleared_at`，不物理删除消息以保留反馈审计证据）。"""
    await SessionService(db).clear_session(session_id, ctx)
    return ok({"session_id": session_id, "cleared": True})


@router.delete("/sessions/{session_id}", response_model=ApiResponse[dict])
async def b_delete_session(
    session_id: str,
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[dict]:
    """B 端逻辑软删会话。"""
    await SessionService(db).delete_session(session_id, ctx)
    return ok({"session_id": session_id, "deleted": True})


@router.get("/sessions/{session_id}/messages", response_model=ApiResponse[PageData[MessageItemResp]])
async def b_list_messages(
    session_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    visibility_filter: str | None = Query(default=None),
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[PageData[MessageItemResp]]:
    """B 端分页查询会话历史消息（D3 实时核验引用权限与有效期）。"""
    data = await SessionService(db).list_messages(
        session_id, ctx, page=page, page_size=page_size, visibility_filter=visibility_filter
    )
    return ok(data)


@router.get("/messages/{message_id}/citations/{index}", response_model=ApiResponse[CitationDetailResp])
async def b_get_citation_detail(
    message_id: str,
    index: int,
    visibility_filter: str | None = Query(default=None),
    ctx: RequestContext = Depends(get_b_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[CitationDetailResp]:
    """B 端查询单条引用溯源原文（D3 实时核验）。"""
    data = await SessionService(db).get_citation_detail(
        message_id, index, ctx, visibility_filter=visibility_filter
    )
    return ok(data)
