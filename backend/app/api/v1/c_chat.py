"""C 端游客问答与会话管理 API 路由模块（M05 + M06）。

所属模块：M05 智能问答引擎 + M06 会话与记忆（API 路由层）
核心职责：
    - 提供 C 端免登录 SSE 流式问答 `POST /api/v1/c/chat/completions`（接入滑动窗口问答限流，
      服务端强制锁定 `effective_scope=["public"]`）。
    - 提供 C 端会话创建/列表/重命名/清空/软删、历史消息查询（D3 实时引用核验）与单条引用溯源详情接口，
      全链路强校验匿名访客凭证 `ctx.visitor_id` 归属（D2）。
核心对外导出：
    - `router`
"""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import check_c_qa_rate_limit, get_c_context, get_db
from app.core.response import ApiResponse, PageData, ok
from app.core.security import RequestContext
from app.schemas.chat import CChatRequest
from app.schemas.session import (
    CitationDetailResp,
    MessageItemResp,
    SessionCreateReq,
    SessionItemResp,
    SessionPatchReq,
)
from app.services.qa_service import QAService
from app.services.session_service import SessionService

router = APIRouter(prefix="/c/chat", tags=["C-Chat"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.post("/completions", dependencies=[Depends(check_c_qa_rate_limit)])
async def c_chat_completions(
    payload: CChatRequest,
    request: Request,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """C 端游客 SSE 流式问答入口（强制仅检索 public 公开知识，建流前校验会话归属与限流）。"""
    qa_service = QAService(db)
    # 建流前完成会话归属校验与记忆加载，失败时直接走全局异常处理器返回 HTTP 4xx JSON
    prepared = await qa_service.prepare_context(ctx, payload)
    headers = {**_SSE_HEADERS, "X-Session-Id": ctx.visitor_id or ""}
    return StreamingResponse(
        qa_service.stream_answer(ctx, payload, prepared, request=request),
        media_type="text/event-stream; charset=utf-8",
        headers=headers,
    )


@router.post("/sessions", response_model=ApiResponse[SessionItemResp])
async def c_create_session(
    payload: SessionCreateReq | None = None,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[SessionItemResp]:
    """C 端新建独立聊天会话并绑定当前匿名访客凭证 `visitor_id`。"""
    data = await SessionService(db).create_session(ctx, payload or SessionCreateReq())
    return ok(data)


@router.get("/sessions", response_model=ApiResponse[dict])
async def c_list_sessions(
    session_ids: str | None = Query(default=None, description="必传逗号分隔会话 ID（1..50），服务端与当前访客取交集"),
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[dict]:
    """C 端查询当前访客持有的聊天会话列表（D2 归属隔离）。"""
    data = await SessionService(db).list_c_sessions(ctx, session_ids)
    return ok(data)


@router.patch("/sessions/{session_id}", response_model=ApiResponse[SessionItemResp])
async def c_patch_session(
    session_id: str,
    payload: SessionPatchReq,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[SessionItemResp]:
    """C 端修改会话标题或默认筛选条件。"""
    data = await SessionService(db).patch_session(session_id, ctx, payload)
    return ok(data)


@router.post("/sessions/{session_id}/clear", response_model=ApiResponse[dict])
async def c_clear_session(
    session_id: str,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[dict]:
    """C 端清空会话历史（仅推进 `cleared_at`，不物理删除消息以保留 M08 反馈审计证据）。"""
    await SessionService(db).clear_session(session_id, ctx)
    return ok({"session_id": session_id, "cleared": True})


@router.delete("/sessions/{session_id}", response_model=ApiResponse[dict])
async def c_delete_session(
    session_id: str,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[dict]:
    """C 端逻辑软删会话。"""
    await SessionService(db).delete_session(session_id, ctx)
    return ok({"session_id": session_id, "deleted": True})


@router.get("/sessions/{session_id}/messages", response_model=ApiResponse[PageData[MessageItemResp]])
async def c_list_messages(
    session_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[PageData[MessageItemResp]]:
    """C 端分页查询会话消息（D3：保留正文，实时核验引用卡片权限与有效期）。"""
    data = await SessionService(db).list_messages(session_id, ctx, page=page, page_size=page_size)
    return ok(data)


@router.get("/messages/{message_id}/citations/{index}", response_model=ApiResponse[CitationDetailResp])
async def c_get_citation_detail(
    message_id: str,
    index: int,
    ctx: RequestContext = Depends(get_c_context),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse[CitationDetailResp]:
    """C 端查询单条引用溯源原文（D3：实时校验文档当前权限与有效期，失效返回 40301）。"""
    data = await SessionService(db).get_citation_detail(message_id, index, ctx)
    return ok(data)
