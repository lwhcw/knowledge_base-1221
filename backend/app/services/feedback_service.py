"""M08 自反馈与知识缺口看板业务服务模块。

所属模块：M08 自反馈与知识缺口（Service 层，对应 docs/specs/M08 §3~§5）
核心职责：
    - 实施 C/B 双端反馈幂等 Upsert：C 端严格按 `visitor_id == ctx.visitor_id` 校验跨会话归属（D2），
      B 端按 `user_id == ctx.user_id` 校验归属，自动从 MongoDB 回填 `source_type` 与 `related_doc_ids`。
    - 实施跨 MySQL + MongoDB 质量统计与知识缺口 Top-N 聚合（含 60s Redis 查询缓存与防除零比率计算）。
    - 实施 B 端反馈明细防 N+1 批量组装，以及仅限 `admin`/`editor` 的 D3 不可变审计溯源
      （忽略 `cleared_at`/`is_deleted`）与 `feedback_audit_view`/`feedback_handle` 审计日志落库。
核心对外导出：
    - `FeedbackService`
"""

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.core.security import RequestContext
from app.db.mongo import get_mongo_db
from app.db.redis import get_redis
from app.models.document import KbDocument
from app.models.feedback import QaFeedback
from app.models.user import SysUser
from app.schemas.feedback import (
    REASON_TAG_LABELS,
    FeedbackDetailResp,
    FeedbackHandleReq,
    FeedbackHandleResp,
    FeedbackListItem,
    FeedbackStatsResp,
    FeedbackSubmitReq,
    FeedbackSubmitResp,
    KnowledgeGapItem,
    ReasonDistributionItem,
    RelatedDocBrief,
    RelatedDocStatusItem,
)
from app.services.audit_service import AuditService
from app.services.session_service import SessionService

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PUNCT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’()（）\[\]【】]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_topic(text: str) -> str:
    """将问题文本归一化为知识缺口聚合主题键（去标点与冗余空白并转小写）。"""
    return _PUNCT_RE.sub("", (text or "").strip()).lower()


class FeedbackService:
    """问答自反馈台账、知识缺口统计与审计溯源服务。"""

    def __init__(self, db: AsyncSession, *, mongo_db=None, redis_client=None) -> None:
        self.db = db
        self.mongo = mongo_db if mongo_db is not None else get_mongo_db()
        self.redis = redis_client if redis_client is not None else get_redis()
        self.session_service = SessionService(db, mongo_db=self.mongo)

    async def submit_feedback(
        self,
        ctx: RequestContext,
        req: FeedbackSubmitReq,
    ) -> FeedbackSubmitResp:
        """C/B 双端提交或修改反馈（基于 `(message_id, client_type)` 幂等 Upsert）。"""
        msg = await self.mongo.chat_messages.find_one({"message_id": req.message_id})
        if msg is None or msg.get("role") != "assistant":
            raise BusinessError(ErrorCode.NOT_FOUND, "目标回答消息不存在")

        # D2 归属强校验：C 端按 visitor_id（允许同一访客跨多个聊天会话提交反馈），B 端按 user_id
        if ctx.client_type == "c_end":
            if msg.get("client_type") != "c_end" or msg.get("visitor_id") != ctx.visitor_id:
                raise BusinessError(ErrorCode.FORBIDDEN, "无权对该消息提交反馈")
        else:
            if msg.get("client_type") != "b_end" or msg.get("user_id") != ctx.user_id:
                raise BusinessError(ErrorCode.FORBIDDEN, "无权对该消息提交反馈")

        source_type = msg.get("source_type") or "none"
        related_doc_ids = sorted(
            {
                int(c["doc_id"])
                for c in (msg.get("citations") or [])
                if c.get("source") == "kb" and c.get("doc_id") is not None
            }
        )

        existing = await self.db.scalar(
            select(QaFeedback).where(
                and_(
                    QaFeedback.message_id == req.message_id,
                    QaFeedback.client_type == ctx.client_type,
                )
            )
        )
        now = _utcnow()
        if existing is None:
            fb = QaFeedback(
                session_id=msg["session_id"],
                message_id=req.message_id,
                client_type=ctx.client_type,
                user_id=ctx.user_id if ctx.client_type == "b_end" else None,
                rating=req.rating,
                reason_tags=req.reason_tags,
                comment=req.comment,
                status="pending",
                related_doc_ids=related_doc_ids or None,
                source_type=source_type,
            )
            self.db.add(fb)
        else:
            fb = existing
            fb.rating = req.rating
            fb.reason_tags = req.reason_tags
            fb.comment = req.comment
            fb.related_doc_ids = related_doc_ids or None
            fb.source_type = source_type
            # M08 §4.2 状态保留规则：已忽略记录被再次点踩则重开为 pending；已解决改为赞不倒退
            if fb.status == "ignored" and req.rating == "down":
                fb.status = "pending"
            fb.updated_at = now

        await self.db.commit()
        await self.db.refresh(fb)
        return FeedbackSubmitResp(
            id=fb.id,
            message_id=fb.message_id,
            rating=fb.rating,
            reason_tags=fb.reason_tags,
            comment=fb.comment,
            status=fb.status,
            updated_at=fb.updated_at or now,
        )

    async def get_stats(
        self,
        *,
        days: int = 7,
        client_type: str | None = None,
        gap_top_n: int = 10,
    ) -> FeedbackStatsResp:
        """聚合近 7/30 天质量统计与知识缺口 Top-N（带 60s Redis 缓存）。"""
        if days not in (7, 30):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "统计天数仅支持 7 或 30")
        if client_type is not None and client_type not in ("c_end", "b_end"):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "client_type 仅支持 c_end 或 b_end")
        if not (1 <= gap_top_n <= 50):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "gap_top_n 须在 1..50 之间")

        cache_key = f"tk:cache:fb:stats:{days}:{client_type or 'all'}:{gap_top_n}"
        try:
            cached = await self.redis.get(cache_key)
            if cached:
                return FeedbackStatsResp.model_validate_json(cached)
        except Exception as exc:
            logger.warning("读取反馈统计缓存失败，直查双库: {}", exc)

        since = _utcnow() - timedelta(days=days)

        # 1. MongoDB 统计非闲聊知识型问答轮次、来源分布与知识缺口候选
        mongo_filter: dict[str, Any] = {
            "role": "assistant",
            "intent": {"$ne": "chitchat"},
            "created_at": {"$gte": since},
        }
        if client_type:
            mongo_filter["client_type"] = client_type

        qa_docs = await self.mongo.chat_messages.find(mongo_filter).to_list(length=10000)
        total_qa_count = len(qa_docs)
        source_dist = {"kb": 0, "web": 0, "hybrid": 0, "none": 0}
        gap_groups: dict[str, dict[str, Any]] = {}

        for m in qa_docs:
            st = m.get("source_type") or "none"
            if st in source_dist:
                source_dist[st] += 1
            else:
                source_dist["none"] += 1

            # 缺口候选：未命中知识库而触发纯联网，或未命中且拒答
            if st in ("web", "none"):
                raw_topic = (m.get("rewritten_query") or "").strip()
                if not raw_topic:
                    continue
                norm_key = _normalize_topic(raw_topic)
                if not norm_key:
                    continue
                entry = gap_groups.get(norm_key)
                created_at = m.get("created_at") or _utcnow()
                if entry is None:
                    gap_groups[norm_key] = {
                        "topic_query": raw_topic,
                        "hit_count": 1,
                        "web_trigger_count": 1 if st == "web" else 0,
                        "miss_count": 1 if st == "none" else 0,
                        "message_ids": {m["message_id"]},
                        "sample_message_id": m["message_id"],
                        "last_asked_at": created_at,
                    }
                else:
                    entry["hit_count"] += 1
                    if st == "web":
                        entry["web_trigger_count"] += 1
                    else:
                        entry["miss_count"] += 1
                    entry["message_ids"].add(m["message_id"])
                    if created_at >= entry["last_asked_at"]:
                        entry["last_asked_at"] = created_at
                        entry["sample_message_id"] = m["message_id"]

        # 2. MySQL 统计近 N 天反馈赞/踩、待处理点踩与原因标签分布
        fb_conds = [QaFeedback.created_at >= since]
        if client_type:
            fb_conds.append(QaFeedback.client_type == client_type)
        fb_rows = list(await self.db.scalars(select(QaFeedback).where(and_(*fb_conds))))

        feedback_count = len(fb_rows)
        up_count = sum(1 for r in fb_rows if r.rating == "up")
        down_count = sum(1 for r in fb_rows if r.rating == "down")
        pending_down_count = sum(1 for r in fb_rows if r.rating == "down" and r.status == "pending")
        down_msg_ids = {r.message_id for r in fb_rows if r.rating == "down"}

        reason_counter: Counter[str] = Counter()
        for r in fb_rows:
            if r.rating == "down" and r.reason_tags:
                for tag in r.reason_tags:
                    reason_counter[tag] += 1

        reason_distribution = [
            ReasonDistributionItem(
                tag=tag,
                label=label,
                count=reason_counter.get(tag, 0),
                ratio=round(reason_counter.get(tag, 0) / down_count, 4) if down_count > 0 else 0.0,
            )
            for tag, label in REASON_TAG_LABELS.items()
        ]
        reason_distribution.sort(key=lambda x: x.count, reverse=True)

        # 3. 排序知识缺口并回填点踩数
        sorted_gaps = sorted(
            gap_groups.values(),
            key=lambda x: (x["hit_count"], x["last_asked_at"]),
            reverse=True,
        )[:gap_top_n]
        knowledge_gaps = [
            KnowledgeGapItem(
                topic_query=g["topic_query"],
                hit_count=g["hit_count"],
                web_trigger_count=g["web_trigger_count"],
                miss_count=g["miss_count"],
                down_count=len(g["message_ids"] & down_msg_ids),
                sample_message_id=g["sample_message_id"],
                last_asked_at=g["last_asked_at"],
            )
            for g in sorted_gaps
        ]

        up_rate = round(up_count / feedback_count, 4) if feedback_count > 0 else 0.0
        down_rate = round(down_count / feedback_count, 4) if feedback_count > 0 else 0.0
        web_turns = source_dist["web"] + source_dist["hybrid"]
        web_search_ratio = round(web_turns / total_qa_count, 4) if total_qa_count > 0 else 0.0

        resp = FeedbackStatsResp(
            days=days,
            total_qa_count=total_qa_count,
            feedback_count=feedback_count,
            up_count=up_count,
            down_count=down_count,
            pending_down_count=pending_down_count,
            up_rate=up_rate,
            down_rate=down_rate,
            web_search_ratio=web_search_ratio,
            reason_distribution=reason_distribution,
            source_distribution=source_dist,
            knowledge_gaps=knowledge_gaps,
        )
        try:
            await self.redis.setex(cache_key, 60, resp.model_dump_json())
        except Exception as exc:
            logger.warning("写入反馈统计缓存失败（已忽略）: {}", exc)
        return resp

    async def list_feedbacks(
        self,
        *,
        status: str | None = None,
        rating: str | None = None,
        reason_tag: str | None = None,
        client_type: str | None = None,
        source_type: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PageData[FeedbackListItem]:
        """分页查询 B 端反馈明细，并防 N+1 批量回填原问题摘要与关联文档简要状态。"""
        conds = []
        if status:
            conds.append(QaFeedback.status == status)
        if rating:
            conds.append(QaFeedback.rating == rating)
        if client_type:
            conds.append(QaFeedback.client_type == client_type)
        if source_type:
            conds.append(QaFeedback.source_type == source_type)
        if start_date:
            conds.append(QaFeedback.created_at >= datetime.combine(start_date, dt_time.min, tzinfo=timezone.utc))
        if end_date:
            conds.append(QaFeedback.created_at <= datetime.combine(end_date, dt_time.max, tzinfo=timezone.utc))

        stmt = select(QaFeedback)
        if conds:
            stmt = stmt.where(and_(*conds))
        stmt = stmt.order_by(QaFeedback.created_at.desc(), QaFeedback.id.desc())
        all_rows = list(await self.db.scalars(stmt))

        # 兼容 MySQL 与 SQLite（单测）的 JSON reason_tag 过滤
        if reason_tag:
            all_rows = [r for r in all_rows if r.reason_tags and reason_tag in r.reason_tags]

        total = len(all_rows)
        offset = (page - 1) * page_size
        page_rows = all_rows[offset : offset + page_size]

        # 防 N+1：一次 MongoDB $in 回填原问题摘要
        msg_ids = [r.message_id for r in page_rows]
        query_preview_map: dict[str, str] = {}
        if msg_ids:
            msgs = await self.mongo.chat_messages.find({"message_id": {"$in": msg_ids}}).to_list(length=len(msg_ids))
            for m in msgs:
                preview = (m.get("rewritten_query") or m.get("content") or "").strip()[:100]
                query_preview_map[m["message_id"]] = preview

        # 防 N+1：一次 MySQL IN 回填关联文档状态
        all_doc_ids = {int(did) for r in page_rows for did in (r.related_doc_ids or [])}
        doc_map: dict[int, KbDocument] = {}
        if all_doc_ids:
            docs = list(await self.db.scalars(select(KbDocument).where(KbDocument.id.in_(all_doc_ids))))
            doc_map = {d.id: d for d in docs}

        items: list[FeedbackListItem] = []
        for r in page_rows:
            rel_docs = []
            for did in r.related_doc_ids or []:
                doc = doc_map.get(int(did))
                rel_docs.append(
                    RelatedDocBrief(
                        doc_id=int(did),
                        title=doc.title if doc else f"已删除文档#{did}",
                        is_deleted=True if (doc is None or doc.is_deleted) else False,
                    )
                )
            items.append(
                FeedbackListItem(
                    id=r.id,
                    session_id=r.session_id,
                    message_id=r.message_id,
                    client_type=r.client_type,
                    user_id=r.user_id,
                    rating=r.rating,
                    reason_tags=r.reason_tags,
                    comment=r.comment,
                    status=r.status,
                    source_type=r.source_type,
                    handler_id=r.handler_id,
                    handle_note=r.handle_note,
                    handled_at=r.handled_at,
                    created_at=r.created_at,
                    user_query_preview=query_preview_map.get(r.message_id, ""),
                    related_docs=rel_docs,
                )
            )
        return PageData(items=items, total=total, page=page, page_size=page_size)

    async def get_feedback_detail(
        self,
        ctx: RequestContext,
        feedback_id: int,
        ip: str | None = None,
    ) -> FeedbackDetailResp:
        """B 端反馈不可变审计详情溯源（仅 `admin`/`editor`，忽略 `cleared_at`/`is_deleted` 并记审计日志）。"""
        if ctx.role not in ("admin", "editor"):
            raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "仅管理员或编辑可查看反馈审计详情")

        fb = await self.db.get(QaFeedback, feedback_id)
        if fb is None:
            raise BusinessError(ErrorCode.NOT_FOUND, "反馈记录不存在")

        handler_name: str | None = None
        if fb.handler_id is not None:
            handler = await self.db.get(SysUser, fb.handler_id)
            handler_name = handler.display_name if handler else None

        # D3 审计证据：忽略 cleared_at 与 is_deleted，还原完整原始快照与前序上下文
        msg, prior_msgs = await self.session_service.get_message_with_context_for_audit(fb.message_id)
        if msg is None:
            snapshot = {"snapshot_missing": True}
        else:
            last_user = next((m for m in reversed(prior_msgs) if m.get("role") == "user"), None)
            snapshot = {
                "snapshot_missing": False,
                "user_query": last_user.get("content", "") if last_user else (msg.get("rewritten_query") or ""),
                "assistant_answer": msg.get("content", ""),
                "rewritten_query": msg.get("rewritten_query"),
                "intent": msg.get("intent"),
                "source_type": msg.get("source_type"),
                "web_search_enabled": msg.get("web_search_enabled"),
                "self_check_passed": msg.get("self_check_passed"),
                "verification_warning": msg.get("verification_warning"),
                "latency_ms": msg.get("latency_ms"),
                "trace_id": msg.get("trace_id"),
                "citations": msg.get("citations") or [],
                "graph_context": msg.get("graph_context") or [],
                "context_messages": [
                    {
                        "message_id": m.get("message_id"),
                        "role": m.get("role"),
                        "content": m.get("content"),
                        "created_at": m.get("created_at"),
                    }
                    for m in prior_msgs
                ],
            }

        today = datetime.now(_SHANGHAI).date()
        related_docs_status: list[RelatedDocStatusItem] = []
        if fb.related_doc_ids:
            docs = list(await self.db.scalars(select(KbDocument).where(KbDocument.id.in_(fb.related_doc_ids))))
            doc_map = {d.id: d for d in docs}
            for did in fb.related_doc_ids:
                doc = doc_map.get(int(did))
                if doc is None:
                    related_docs_status.append(
                        RelatedDocStatusItem(
                            doc_id=int(did),
                            title=f"已删除文档#{did}",
                            current_version=0,
                            is_enabled=False,
                            is_deleted=True,
                            is_expired=False,
                        )
                    )
                else:
                    is_expired = bool(doc.valid_to is not None and doc.valid_to < today)
                    related_docs_status.append(
                        RelatedDocStatusItem(
                            doc_id=doc.id,
                            title=doc.title,
                            current_version=doc.current_version,
                            is_enabled=bool(doc.is_enabled),
                            is_deleted=bool(doc.is_deleted),
                            is_expired=is_expired,
                        )
                    )

        # D3 强制审计留痕：每次查看不可变审计快照必须写入 feedback_audit_view 日志
        await AuditService.record(
            self.db,
            user_id=ctx.user_id,
            action="feedback_audit_view",
            target_type="qa_feedback",
            target_id=str(feedback_id),
            detail={
                "message_id": fb.message_id,
                "session_id": fb.session_id,
                "client_type": fb.client_type,
            },
            ip=ip or ctx.ip,
            trace_id=ctx.trace_id,
        )
        await self.db.commit()

        fb_dict = {
            "id": fb.id,
            "session_id": fb.session_id,
            "message_id": fb.message_id,
            "client_type": fb.client_type,
            "user_id": fb.user_id,
            "rating": fb.rating,
            "reason_tags": fb.reason_tags,
            "comment": fb.comment,
            "status": fb.status,
            "source_type": fb.source_type,
            "related_doc_ids": fb.related_doc_ids or [],
            "handler_id": fb.handler_id,
            "handler_name": handler_name,
            "handle_note": fb.handle_note,
            "handled_at": fb.handled_at,
            "created_at": fb.created_at,
            "updated_at": fb.updated_at,
        }
        return FeedbackDetailResp(
            feedback=fb_dict,
            conversation_snapshot=snapshot,
            related_docs_status=related_docs_status,
        )

    async def handle_feedback(
        self,
        ctx: RequestContext,
        feedback_id: int,
        req: FeedbackHandleReq,
        ip: str | None = None,
    ) -> FeedbackHandleResp:
        """B 端反馈处理状态流转（仅 `admin`/`editor`，同事务写入 `feedback_handle` 审计日志）。"""
        if ctx.role not in ("admin", "editor"):
            raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "仅管理员或编辑可处理反馈状态")

        fb = await self.db.get(QaFeedback, feedback_id)
        if fb is None:
            raise BusinessError(ErrorCode.NOT_FOUND, "反馈记录不存在")

        old_status = fb.status
        now = _utcnow()
        fb.status = req.status
        fb.handler_id = ctx.user_id
        fb.handle_note = req.handle_note
        fb.handled_at = now

        await AuditService.record(
            self.db,
            user_id=ctx.user_id,
            action="feedback_handle",
            target_type="qa_feedback",
            target_id=str(feedback_id),
            detail={
                "from_status": old_status,
                "to_status": req.status,
                "handle_note": req.handle_note,
            },
            ip=ip or ctx.ip,
            trace_id=ctx.trace_id,
        )
        await self.db.commit()
        await self.db.refresh(fb)
        return FeedbackHandleResp(
            id=fb.id,
            status=fb.status,
            handler_id=fb.handler_id,
            handle_note=fb.handle_note,
            handled_at=fb.handled_at,
        )
