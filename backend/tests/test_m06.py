"""M06 会话与记忆单元测试（覆盖 D2 访客归属、清空保证据与 D3 历史/多轮记忆隔离）。"""

from datetime import date, timedelta

import pytest

from app.core.exceptions import BusinessError, ErrorCode
from app.core.security import build_b_context, build_c_context
from app.models.document import KbDocument
from app.schemas.session import SessionCreateReq
from app.services.session_service import WITHDRAWN_CITATION_NOTICE, SessionService
from tests.phase3_fakes import FakeMongoDB, make_memory_async_db


async def _make_db_session():
    return make_memory_async_db()


async def _seed_doc(
    db,
    *,
    doc_id: int,
    title: str,
    visibility: str = "public",
    is_enabled: bool = True,
    is_deleted: bool = False,
    current_version: int = 1,
    valid_to: date | None = None,
) -> KbDocument:
    doc = KbDocument(
        id=doc_id,
        title=title,
        category="food",
        destination_id=1,
        destination_path="/云南/大理",
        visibility=visibility,
        valid_from=date.today() - timedelta(days=10),
        valid_to=valid_to,
        is_enabled=1 if is_enabled else 0,
        is_deleted=1 if is_deleted else 0,
        parse_status="ready",
        current_version=current_version,
        file_ext="md",
        file_size=128,
        minio_object_key=f"raw/{doc_id}.md",
        created_by=1,
        updated_by=1,
    )
    db.add(doc)
    await db.commit()
    return doc


@pytest.mark.asyncio
async def test_d2_visitor_isolation_and_session_ids_intersection():
    """D2：C 端不同访客无法互相访问会话，传入他人 session_ids 仅返回本人交集。"""
    db = await _make_db_session()
    mongo = FakeMongoDB()
    svc = SessionService(db, mongo_db=mongo)
    vis_a = build_c_context("vis_aaaaaaaa")
    vis_b = build_c_context("vis_bbbbbbbb")
    try:
        sess_a = await svc.create_session(vis_a, SessionCreateReq())
        sess_b = await svc.create_session(vis_b, SessionCreateReq())

        listed = await svc.list_c_sessions(vis_a, f"{sess_a.session_id},{sess_b.session_id}")
        assert [s.session_id for s in listed["items"]] == [sess_a.session_id]

        with pytest.raises(BusinessError) as exc_info:
            await svc.list_messages(sess_a.session_id, vis_b)
        assert exc_info.value.code == ErrorCode.FORBIDDEN
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_clear_session_preserves_audit_evidence():
    """清空会话仅推进 cleared_at，普通历史页不可见但审计方法仍可读到完整原始快照。"""
    db = await _make_db_session()
    mongo = FakeMongoDB()
    svc = SessionService(db, mongo_db=mongo)
    vis_a = build_c_context("vis_aaaaaaaa")
    try:
        sess = await svc.create_session(vis_a, SessionCreateReq())
        await svc.save_turn(
            session_id=sess.session_id,
            ctx=vis_a,
            user_query="大理有什么美食？",
            assistant_message_id="msg_a_001",
            assistant_content="推荐烤乳扇[1]。",
            effective_scope=["public"],
            intent="travel_qa",
            rewritten_query="大理美食",
            web_search_enabled=True,
            source_type="kb",
            source_doc_refs=[{"doc_id": 10, "version": 1}],
            citations=[{"index": 1, "source": "kb", "doc_id": 10, "version": 1, "snippet": "烤乳扇"}],
            graph_context=[],
            self_check_passed=True,
            verification_warning=None,
            latency_ms=800,
            trace_id="tr_1",
        )
        await svc.clear_session(sess.session_id, vis_a)
        page = await svc.list_messages(sess.session_id, vis_a)
        assert page.total == 0

        # 审计视角忽略 cleared_at，仍可还原完整原消息与用户前问
        audit_msg, prior = await svc.get_message_with_context_for_audit("msg_a_001")
        assert audit_msg is not None
        assert audit_msg["content"] == "推荐烤乳扇[1]。"
        assert len(prior) == 1 and prior[0]["content"] == "大理有什么美食？"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_d3_ordinary_history_preserves_body_and_revokes_invalid_citations():
    """D3：公开文档转内部后，C 端历史页保留正文，引用替换为失效提示，且溯源详情返 40301。"""
    db = await _make_db_session()
    mongo = FakeMongoDB()
    svc = SessionService(db, mongo_db=mongo)
    vis_a = build_c_context("vis_aaaaaaaa")
    try:
        doc = await _seed_doc(db, doc_id=10, title="大理美食指南", visibility="public")
        sess = await svc.create_session(vis_a, SessionCreateReq())
        await svc.save_turn(
            session_id=sess.session_id,
            ctx=vis_a,
            user_query="大理美食",
            assistant_message_id="msg_a_002",
            assistant_content="推荐人民路烤乳扇[1]。",
            effective_scope=["public"],
            intent="travel_qa",
            rewritten_query="大理美食",
            web_search_enabled=True,
            source_type="kb",
            source_doc_refs=[{"doc_id": 10, "version": 1}],
            citations=[{"index": 1, "source": "kb", "doc_id": 10, "version": 1, "doc_title": "大理美食指南", "snippet": "烤乳扇原文"}],
            graph_context=[],
            self_check_passed=True,
            verification_warning=None,
            latency_ms=600,
            trace_id="tr_2",
        )

        # 文档转为 internal
        doc.visibility = "internal"
        await db.commit()

        page = await svc.list_messages(sess.session_id, vis_a)
        assistant = [m for m in page.items if m.role == "assistant"][0]
        assert assistant.content == "推荐人民路烤乳扇[1]。"
        assert assistant.citations[0]["expired_or_withdrawn"] is True
        assert assistant.citations[0]["notice"] == WITHDRAWN_CITATION_NOTICE
        assert "snippet" not in assistant.citations[0]

        with pytest.raises(BusinessError) as exc_info:
            await svc.get_citation_detail("msg_a_002", 1, vis_a)
        assert exc_info.value.code == ErrorCode.FORBIDDEN
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_d3_window_memory_excludes_cross_scope_and_revoked_same_scope_turns():
    """D3：多轮滑窗严格隔离跨范围轮次，且即使范围未变，已撤回/转内部文档关联轮次也不得进入模型上下文。"""
    db = await _make_db_session()
    mongo = FakeMongoDB()
    svc = SessionService(db, mongo_db=mongo)
    b_ctx = build_b_context(1, "admin", "admin", "jti_1")
    try:
        doc_live = await _seed_doc(db, doc_id=21, title="公开有效攻略", visibility="public")
        doc_revoked = await _seed_doc(db, doc_id=22, title="原公开后转内部资料", visibility="public")
        doc_internal = await _seed_doc(db, doc_id=23, title="内部底价表", visibility="internal")
        sess = await svc.create_session(b_ctx, SessionCreateReq())

        # 轮次 1：公开有效文档
        await svc.save_turn(
            session_id=sess.session_id, ctx=b_ctx, user_query="有效问题",
            assistant_message_id="m1", assistant_content="有效回答",
            effective_scope=["public"], intent="travel_qa", rewritten_query="有效问题",
            web_search_enabled=True, source_type="kb",
            source_doc_refs=[{"doc_id": doc_live.id, "version": 1}],
            citations=[], graph_context=[], self_check_passed=True,
            verification_warning=None, latency_ms=100, trace_id="t1",
        )
        # 轮次 2：当时为 public，随后文档被转为 internal（同范围撤权场景）
        await svc.save_turn(
            session_id=sess.session_id, ctx=b_ctx, user_query="已撤回问题",
            assistant_message_id="m2", assistant_content="已撤回回答",
            effective_scope=["public"], intent="travel_qa", rewritten_query="已撤回问题",
            web_search_enabled=True, source_type="kb",
            source_doc_refs=[{"doc_id": doc_revoked.id, "version": 1}],
            citations=[], graph_context=[], self_check_passed=True,
            verification_warning=None, latency_ms=100, trace_id="t2",
        )
        # 轮次 3：B 端 all 视角产生的内部轮次（跨范围场景）
        await svc.save_turn(
            session_id=sess.session_id, ctx=b_ctx, user_query="内部底价多少",
            assistant_message_id="m3", assistant_content="内部底价 180 元",
            effective_scope=["public", "internal"], intent="travel_qa", rewritten_query="内部底价",
            web_search_enabled=True, source_type="kb",
            source_doc_refs=[{"doc_id": doc_internal.id, "version": 1}],
            citations=[], graph_context=[], self_check_passed=True,
            verification_warning=None, latency_ms=100, trace_id="t3",
        )

        # 将 doc_revoked 转为 internal
        doc_revoked.visibility = "internal"
        await db.commit()

        # 当前以 public 视角加载窗口记忆：仅轮次 1 可进入上下文，轮次 2（同范围转内部）与轮次 3（跨范围）均须剔除
        window = await svc.load_window_messages(sess.session_id, b_ctx, ["public"])
        contents = [m["content"] for m in window]
        assert contents == ["有效问题", "有效回答"]
    finally:
        await db.close()
