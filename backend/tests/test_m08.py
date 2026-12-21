"""M08 自反馈与知识缺口看板单元测试（覆盖 D2 跨会话归属、幂等 Upsert、统计缺口、D3 不可变审计与处理流转）。"""

from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.exceptions import BusinessError, ErrorCode
from app.core.security import build_b_context, build_c_context
from app.models.document import KbDocument
from app.models.user import SysAuditLog
from app.schemas.feedback import FeedbackHandleReq, FeedbackSubmitReq
from app.schemas.session import SessionCreateReq
from app.services.feedback_service import FeedbackService
from app.services.session_service import SessionService
from tests.phase3_fakes import FakeMongoDB, FakeRedis, make_memory_async_db


async def _make_db():
    return make_memory_async_db()


async def _seed_doc(db, doc_id: int, title: str = "大理景区票价") -> KbDocument:
    doc = KbDocument(
        id=doc_id,
        title=title,
        category="scenic",
        destination_id=1,
        destination_path="/云南/大理",
        visibility="public",
        valid_from=date.today() - timedelta(days=5),
        valid_to=None,
        is_enabled=1,
        is_deleted=0,
        parse_status="ready",
        current_version=1,
        file_ext="md",
        file_size=100,
        minio_object_key=f"raw/{doc_id}.md",
        created_by=1,
        updated_by=1,
    )
    db.add(doc)
    await db.commit()
    return doc


def test_feedback_validation_rules():
    """M08-TC03：点踩必须提供原因标签，点赞强制清空原因与说明。"""
    with pytest.raises(ValidationError):
        FeedbackSubmitReq(message_id="m1", rating="down", reason_tags=[])

    up_req = FeedbackSubmitReq(message_id="m1", rating="up", reason_tags=["outdated"], comment="ignored")
    assert up_req.reason_tags is None
    assert up_req.comment is None


@pytest.mark.asyncio
async def test_d2_multi_session_feedback_and_idempotent_upsert():
    """M08-TC01 & TC02：同一访客跨两个聊天会话均可提反馈，他人/跨端返 40301，同消息幂等覆盖。"""
    db = await _make_db()
    mongo = FakeMongoDB()
    redis = FakeRedis()
    vis_a = build_c_context("vis_aaaaaaaa")
    vis_b = build_c_context("vis_bbbbbbbb")
    try:
        sess_svc = SessionService(db, mongo_db=mongo)
        fb_svc = FeedbackService(db, mongo_db=mongo, redis_client=redis)

        s1 = await sess_svc.create_session(vis_a, SessionCreateReq())
        s2 = await sess_svc.create_session(vis_a, SessionCreateReq())
        for sid, mid in ((s1.session_id, "msg_a_1"), (s2.session_id, "msg_a_2")):
            await sess_svc.save_turn(
                session_id=sid, ctx=vis_a, user_query="苍山门票", assistant_message_id=mid,
                assistant_content="门票 90 元[1]", effective_scope=["public"], intent="travel_qa",
                rewritten_query="苍山门票", web_search_enabled=True, source_type="kb",
                source_doc_refs=[{"doc_id": 12, "version": 1}],
                citations=[{"index": 1, "source": "kb", "doc_id": 12, "version": 1, "snippet": "门票90"}],
                graph_context=[], self_check_passed=True, verification_warning=None,
                latency_ms=500, trace_id="tr_1",
            )

        # 同一访客对两个不同会话中的消息均提交成功
        r1 = await fb_svc.submit_feedback(
            vis_a, FeedbackSubmitReq(message_id="msg_a_1", rating="down", reason_tags=["outdated"], comment="已涨到120")
        )
        r2 = await fb_svc.submit_feedback(
            vis_a, FeedbackSubmitReq(message_id="msg_a_2", rating="up")
        )
        assert r1.rating == "down" and r2.rating == "up"

        # 同一消息再次提交改为 up：幂等复用原 ID 并清空原因
        r1_updated = await fb_svc.submit_feedback(vis_a, FeedbackSubmitReq(message_id="msg_a_1", rating="up"))
        assert r1_updated.id == r1.id
        assert r1_updated.rating == "up"
        assert r1_updated.reason_tags is None

        # 访客 B 越权提交访客 A 的消息：40301
        with pytest.raises(BusinessError) as exc_info:
            await fb_svc.submit_feedback(vis_b, FeedbackSubmitReq(message_id="msg_a_1", rating="up"))
        assert exc_info.value.code == ErrorCode.FORBIDDEN
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stats_and_knowledge_gaps_and_audit_detail_and_handle():
    """M08-TC04/05/06：统计看板、知识缺口 Top-N、清空会话后不可变审计溯源、角色拦截与处理审计日志。"""
    db = await _make_db()
    mongo = FakeMongoDB()
    redis = FakeRedis()
    vis_a = build_c_context("vis_aaaaaaaa")
    editor = build_b_context(2, "ed", "editor", "jti_ed")
    staff = build_b_context(3, "st", "staff", "jti_st")
    try:
        await _seed_doc(db, doc_id=12, title="苍山票价指南")
        sess_svc = SessionService(db, mongo_db=mongo)
        fb_svc = FeedbackService(db, mongo_db=mongo, redis_client=redis)
        sess = await sess_svc.create_session(vis_a, SessionCreateReq())

        # 写入 4 条非闲聊问答：2 kb + 1 web + 1 hybrid，其中 web 为“苍山索道冬季停运时间”
        specs = [
            ("m_kb_1", "kb", "苍山门票", [{"index": 1, "source": "kb", "doc_id": 12, "version": 1, "snippet": "90元"}]),
            ("m_kb_2", "kb", "大理美食", []),
            ("m_web_1", "web", "苍山索道冬季停运时间", []),
            ("m_hyb_1", "hybrid", "大理古城去苍山怎么走", []),
        ]
        for mid, stype, q, cits in specs:
            await sess_svc.save_turn(
                session_id=sess.session_id, ctx=vis_a, user_query=q, assistant_message_id=mid,
                assistant_content=f"回答:{q}", effective_scope=["public"], intent="travel_qa",
                rewritten_query=q, web_search_enabled=True, source_type=stype,
                source_doc_refs=[{"doc_id": 12, "version": 1}] if cits else [],
                citations=cits, graph_context=[], self_check_passed=True,
                verification_warning=None, latency_ms=400, trace_id="tr_stat",
            )

        fb = await fb_svc.submit_feedback(
            vis_a, FeedbackSubmitReq(message_id="m_web_1", rating="down", reason_tags=["missing_info"], comment="缺停运时间")
        )
        await fb_svc.submit_feedback(vis_a, FeedbackSubmitReq(message_id="m_kb_1", rating="up"))

        # 看板统计校验：total_qa_count=4, web+hybrid=2 -> web_search_ratio=0.5000
        stats = await fb_svc.get_stats(days=7, gap_top_n=10)
        assert stats.total_qa_count == 4
        assert stats.web_search_ratio == 0.5
        assert stats.up_count == 1 and stats.down_count == 1
        assert stats.knowledge_gaps[0].topic_query == "苍山索道冬季停运时间"
        assert stats.knowledge_gaps[0].down_count == 1

        # 清空并软删原会话后，staff 查详情返 40302，editor 仍可读到完整不可变快照并记审计日志
        await sess_svc.clear_session(sess.session_id, vis_a)
        await sess_svc.delete_session(sess.session_id, vis_a)

        with pytest.raises(BusinessError) as staff_exc:
            await fb_svc.get_feedback_detail(staff, fb.id)
        assert staff_exc.value.code == ErrorCode.ROLE_FORBIDDEN

        detail = await fb_svc.get_feedback_detail(editor, fb.id)
        assert detail.conversation_snapshot["snapshot_missing"] is False
        assert detail.conversation_snapshot["user_query"] == "苍山索道冬季停运时间"

        # 处理状态流转：staff 返 40302，editor 成功更新并写审计日志
        with pytest.raises(BusinessError) as handle_exc:
            await fb_svc.handle_feedback(staff, fb.id, FeedbackHandleReq(status="resolved"))
        assert handle_exc.value.code == ErrorCode.ROLE_FORBIDDEN

        handled = await fb_svc.handle_feedback(
            editor, fb.id, FeedbackHandleReq(status="resolved", handle_note="已补充索道停运公告")
        )
        assert handled.status == "resolved"
        assert handled.handler_id == editor.user_id

        logs = list(await db.scalars(select(SysAuditLog).order_by(SysAuditLog.id)))
        assert [lg.action for lg in logs] == ["feedback_audit_view", "feedback_handle"]
    finally:
        await db.close()
