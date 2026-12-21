"""M06 会话与记忆服务模块（MongoDB 持久化 + D2 访客归属 + D3 历史与记忆隔离）。

所属模块：M06 会话与记忆（Service 层）
核心职责：
    - 提供 C/B 端会话 CRUD、清空（仅写 `cleared_at` 不物理删）与软删，强校验 `visitor_id`/`user_id` 归属。
    - 实施 D3 三路隔离：
      1. 普通历史页（`list_messages`）：保留正文，实时核验引用权限与时效，失效项替换为「来源资料已更新或下架」；
      2. 模型多轮记忆（`load_window_messages`）：6 轮/2000 Token 滑窗，按 `effective_scope` 严格隔离，
         且即使范围未变也剔除已撤回/禁用/过期/换版/转内部文档关联的旧轮次；
      3. 反馈审计（`get_message_with_context`）：忽略 `cleared_at` 与 `is_deleted`，返回完整不可变原始快照。
    - 提供 `save_turn()` 供 M05 问答落库与首轮自动标题生成。
核心对外导出：
    - `WITHDRAWN_CITATION_NOTICE`
    - `SessionService`
    - `verify_live_doc_refs`
"""

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.core.security import RequestContext, resolve_effective_scope
from app.db.mongo import get_mongo_db
from app.models.document import KbDocument
from app.schemas.session import (
    CitationDetailResp,
    MessageItemResp,
    SessionCreateReq,
    SessionItemResp,
    SessionPatchReq,
)

WITHDRAWN_CITATION_NOTICE = "来源资料已更新或下架"
DEFAULT_SESSION_TITLE = "下一站去哪"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_MAX_WINDOW_TURNS = 6
_MAX_WINDOW_TOKENS = 2000


_LAST_UTC_TS: datetime | None = None


def _utcnow() -> datetime:
    """返回严格单调递增的 UTC 时间戳，避免 Windows 低分辨率时钟导致同毫秒消息与清屏水位倒序。"""
    global _LAST_UTC_TS
    now = datetime.now(timezone.utc)
    if _LAST_UTC_TS is not None and now <= _LAST_UTC_TS:
        now = _LAST_UTC_TS + timedelta(microseconds=1)
    _LAST_UTC_TS = now
    return now


def _estimate_tokens(text: str) -> int:
    """粗略估算中英文混合文本 Token 数（中文约 1 字 1 Token，ASCII 约 4 字符 1 Token）。"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_len = len(text) - non_ascii
    return non_ascii + max(1, ascii_len // 4)


def _is_doc_accessible(
    doc: KbDocument | None,
    expected_version: int | None,
    allowed_scope: set[str],
    today,
) -> bool:
    """按红线 1 / P0-01 / P0-02 核验单篇文档当前是否仍在有效可见范围内。"""
    if doc is None or doc.is_deleted or not doc.is_enabled or doc.parse_status != "ready":
        return False
    if doc.visibility not in allowed_scope:
        return False
    if expected_version is not None and doc.current_version != expected_version:
        return False
    if doc.valid_from > today:
        return False
    if doc.valid_to is not None and doc.valid_to < today:
        return False
    return True


async def verify_live_doc_refs(
    db: AsyncSession,
    doc_ids: set[int],
    allowed_scope: list[str],
) -> dict[int, KbDocument]:
    """批量从 MySQL 读取候选文档，返回当前仍有效且在 `allowed_scope` 内的 `{doc_id: KbDocument}`。"""
    if not doc_ids:
        return {}
    today = datetime.now(_SHANGHAI).date()
    scope_set = set(allowed_scope)
    rows = list(await db.scalars(select(KbDocument).where(KbDocument.id.in_(doc_ids))))
    valid: dict[int, KbDocument] = {}
    for doc in rows:
        if _is_doc_accessible(doc, None, scope_set, today):
            valid[doc.id] = doc
    return valid


class SessionService:
    """管理 MongoDB `chat_sessions` 与 `chat_messages`，并联动 MySQL 实施 D3 权限核验。"""

    def __init__(self, db: AsyncSession, mongo_db=None) -> None:
        """注入 MySQL 会话与可选 MongoDB 实例（测试可替换为内存替身）。"""
        self.db = db
        self.mongo = mongo_db if mongo_db is not None else get_mongo_db()

    @staticmethod
    def _to_session_resp(doc: dict[str, Any]) -> SessionItemResp:
        return SessionItemResp(
            session_id=doc["session_id"],
            title=doc.get("title") or DEFAULT_SESSION_TITLE,
            default_destination_path=doc.get("default_destination_path"),
            default_category=doc.get("default_category"),
            message_count=int(doc.get("message_count", 0)),
            created_at=doc["created_at"],
            updated_at=doc["updated_at"],
        )

    @staticmethod
    def _assert_session_owner(session_doc: dict[str, Any] | None, ctx: RequestContext) -> dict[str, Any]:
        """D2 归属强校验：跨端或跨访客/跨用户一律拒绝 `40301`。"""
        if session_doc is None or session_doc.get("is_deleted"):
            raise BusinessError(ErrorCode.NOT_FOUND, "会话不存在")
        if session_doc.get("client_type") != ctx.client_type:
            raise BusinessError(ErrorCode.FORBIDDEN, "无权访问该会话")
        if ctx.client_type == "c_end":
            if session_doc.get("visitor_id") != ctx.visitor_id:
                raise BusinessError(ErrorCode.FORBIDDEN, "无权访问他人会话")
        else:
            if session_doc.get("user_id") != ctx.user_id:
                raise BusinessError(ErrorCode.FORBIDDEN, "无权访问他人会话")
        return session_doc

    async def create_session(
        self, ctx: RequestContext, req: SessionCreateReq | None = None
    ) -> SessionItemResp:
        """为当前访客（C 端）或登录员工（B 端）创建新会话。"""
        now = _utcnow()
        assistant_time = _utcnow()
        session_id = f"sess_{uuid4().hex}"
        doc = {
            "session_id": session_id,
            "client_type": ctx.client_type,
            "visitor_id": ctx.visitor_id if ctx.client_type == "c_end" else None,
            "user_id": ctx.user_id if ctx.client_type == "b_end" else None,
            "title": DEFAULT_SESSION_TITLE,
            "default_destination_path": req.default_destination_path if req else None,
            "default_category": req.default_category if req else None,
            "message_count": 0,
            "cleared_at": None,
            "is_deleted": False,
            "created_at": now,
            "updated_at": now,
        }
        await self.mongo.chat_sessions.insert_one(doc)
        return self._to_session_resp(doc)

    async def get_owned_session(self, session_id: str, ctx: RequestContext) -> dict[str, Any]:
        """读取并校验指定会话归属，供 M05 问答与 M06 内部复用。"""
        doc = await self.mongo.chat_sessions.find_one({"session_id": session_id})
        return self._assert_session_owner(doc, ctx)

    async def ensure_or_create_session(
        self,
        ctx: RequestContext,
        session_id: str | None,
        *,
        default_destination_path: str | None = None,
        default_category: str | None = None,
    ) -> dict[str, Any]:
        """供 M05 问答入口使用：传入 `session_id` 时强校验归属，缺省时新建并绑定当前访客/员工。"""
        if session_id:
            return await self.get_owned_session(session_id, ctx)
        created = await self.create_session(
            ctx,
            SessionCreateReq(
                default_destination_path=default_destination_path,
                default_category=default_category,
            ),
        )
        return await self.get_owned_session(created.session_id, ctx)

    async def list_c_sessions(
        self, ctx: RequestContext, session_ids_raw: str | None
    ) -> dict[str, Any]:
        """C 端查询访客持有的会话列表：必传 1~50 个 `session_ids`，服务端再与 `visitor_id` 取交集。"""
        ids = [item.strip() for item in (session_ids_raw or "").split(",") if item.strip()]
        if not ids or len(ids) > 50:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "session_ids 必填且数量须在 1 至 50 个之间")
        cursor = self.mongo.chat_sessions.find(
            {
                "session_id": {"$in": ids},
                "client_type": "c_end",
                "visitor_id": ctx.visitor_id,
                "is_deleted": False,
            }
        ).sort("updated_at", -1)
        docs = await cursor.to_list(length=50)
        items = [self._to_session_resp(doc) for doc in docs]
        return {"items": items, "total": len(items)}

    async def list_b_sessions(
        self,
        ctx: RequestContext,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PageData[SessionItemResp]:
        """B 端分页查询当前登录用户的会话列表。"""
        query: dict[str, Any] = {
            "client_type": "b_end",
            "user_id": ctx.user_id,
            "is_deleted": False,
        }
        if keyword and keyword.strip():
            query["title"] = {"$regex": keyword.strip(), "$options": "i"}
        total = int(await self.mongo.chat_sessions.count_documents(query))
        if total == 0:
            return PageData(items=[], total=0, page=page, page_size=page_size)
        cursor = (
            self.mongo.chat_sessions.find(query)
            .sort("updated_at", -1)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        docs = await cursor.to_list(length=page_size)
        return PageData(
            items=[self._to_session_resp(doc) for doc in docs],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def patch_session(
        self, session_id: str, ctx: RequestContext, req: SessionPatchReq
    ) -> SessionItemResp:
        """重命名会话或更新默认筛选条件。"""
        await self.get_owned_session(session_id, ctx)
        updates: dict[str, Any] = {"updated_at": _utcnow()}
        if req.title is not None:
            updates["title"] = req.title.strip()
        if "default_destination_path" in req.model_fields_set:
            updates["default_destination_path"] = req.default_destination_path
        if "default_category" in req.model_fields_set:
            updates["default_category"] = req.default_category
        await self.mongo.chat_sessions.update_one({"session_id": session_id}, {"$set": updates})
        updated = await self.mongo.chat_sessions.find_one({"session_id": session_id})
        return self._to_session_resp(updated)

    async def clear_session(self, session_id: str, ctx: RequestContext) -> None:
        """清空会话仅记录 `cleared_at` 并归零消息数，绝不物理删除 `chat_messages`（保障 M08 反馈证据）。"""
        await self.get_owned_session(session_id, ctx)
        now = _utcnow()
        assistant_time = _utcnow()
        await self.mongo.chat_sessions.update_one(
            {"session_id": session_id},
            {"$set": {"cleared_at": now, "message_count": 0, "title": DEFAULT_SESSION_TITLE, "updated_at": now}},
        )

    async def delete_session(self, session_id: str, ctx: RequestContext) -> None:
        """软删除会话，不影响 M08 反馈审计读取历史消息快照。"""
        await self.get_owned_session(session_id, ctx)
        await self.mongo.chat_sessions.update_one(
            {"session_id": session_id},
            {"$set": {"is_deleted": True, "updated_at": _utcnow()}},
        )

    async def list_messages(
        self,
        session_id: str,
        ctx: RequestContext,
        page: int = 1,
        page_size: int = 20,
        visibility_filter: str | None = None,
    ) -> PageData[MessageItemResp]:
        """普通历史页分页读取消息：保留回答正文，按当前权限与有效期实时核验引用卡片（D3）。"""
        session_doc = await self.get_owned_session(session_id, ctx)
        effective_scope = resolve_effective_scope(ctx, visibility_filter)

        msg_query: dict[str, Any] = {"session_id": session_id}
        if session_doc.get("cleared_at") is not None:
            msg_query["created_at"] = {"$gt": session_doc["cleared_at"]}

        total = int(await self.mongo.chat_messages.count_documents(msg_query))
        if total == 0:
            return PageData(items=[], total=0, page=page, page_size=page_size)

        cursor = (
            self.mongo.chat_messages.find(msg_query)
            .sort("created_at", 1)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        raw_msgs = await cursor.to_list(length=page_size)

        # 收集本页全部知识库引用文档 ID，一次性查 MySQL 批量核验
        kb_doc_ids: set[int] = set()
        for msg in raw_msgs:
            for cit in msg.get("citations") or []:
                if cit.get("source") == "kb" and cit.get("doc_id") is not None:
                    kb_doc_ids.add(int(cit["doc_id"]))
            for gc in msg.get("graph_context") or []:
                if isinstance(gc, dict) and gc.get("doc_id") is not None:
                    kb_doc_ids.add(int(gc["doc_id"]))

        live_docs = await verify_live_doc_refs(self.db, kb_doc_ids, effective_scope)
        items: list[MessageItemResp] = []
        for msg in raw_msgs:
            sanitized_citations: list[dict[str, Any]] = []
            for cit in msg.get("citations") or []:
                if cit.get("source") == "kb":
                    doc_id = cit.get("doc_id")
                    ver = cit.get("version")
                    doc = live_docs.get(int(doc_id)) if doc_id is not None else None
                    if doc is None or (ver is not None and doc.current_version != ver):
                        sanitized_citations.append(
                            {
                                "index": cit.get("index"),
                                "source": "kb",
                                "expired_or_withdrawn": True,
                                "notice": WITHDRAWN_CITATION_NOTICE,
                            }
                        )
                        continue
                sanitized_citations.append(cit)

            sanitized_graph: list[dict[str, Any]] = []
            for gc in msg.get("graph_context") or []:
                if isinstance(gc, dict) and gc.get("doc_id") is not None:
                    doc = live_docs.get(int(gc["doc_id"]))
                    ver = gc.get("version")
                    if doc is None or (ver is not None and doc.current_version != ver):
                        continue
                    sanitized_graph.append(gc)

            items.append(
                MessageItemResp(
                    message_id=msg["message_id"],
                    session_id=msg["session_id"],
                    role=msg["role"],
                    content=msg["content"],
                    effective_scope=msg.get("effective_scope"),
                    intent=msg.get("intent"),
                    source_type=msg.get("source_type"),
                    citations=sanitized_citations,
                    graph_context=sanitized_graph,
                    self_check_passed=msg.get("self_check_passed"),
                    verification_warning=msg.get("verification_warning"),
                    latency_ms=msg.get("latency_ms"),
                    created_at=msg["created_at"],
                )
            )
        return PageData(items=items, total=total, page=page, page_size=page_size)

    async def get_citation_detail(
        self,
        message_id: str,
        index: int,
        ctx: RequestContext,
        visibility_filter: str | None = None,
    ) -> CitationDetailResp:
        """普通溯源详情二次核验（D3）：校验消息归属与来源文档当前权限/有效期。"""
        effective_scope = resolve_effective_scope(ctx, visibility_filter)
        msg = await self.mongo.chat_messages.find_one({"message_id": message_id})
        if msg is None:
            raise BusinessError(ErrorCode.NOT_FOUND, "消息不存在")
        await self.get_owned_session(msg["session_id"], ctx)

        target = next(
            (cit for cit in (msg.get("citations") or []) if cit.get("index") == index), None
        )
        if target is None:
            raise BusinessError(ErrorCode.NOT_FOUND, "引用不存在")

        if target.get("source") == "kb":
            doc_id = target.get("doc_id")
            ver = target.get("version")
            live_docs = await verify_live_doc_refs(
                self.db, {int(doc_id)} if doc_id is not None else set(), effective_scope
            )
            doc = live_docs.get(int(doc_id)) if doc_id is not None else None
            if doc is None or (ver is not None and doc.current_version != ver):
                raise BusinessError(ErrorCode.FORBIDDEN, WITHDRAWN_CITATION_NOTICE)

        return CitationDetailResp(
            message_id=message_id,
            index=index,
            source=target.get("source", "kb"),
            doc_id=target.get("doc_id"),
            version=target.get("version"),
            doc_title=target.get("doc_title") or target.get("title"),
            visibility=target.get("visibility"),
            category=target.get("category"),
            destination_path=target.get("destination_path"),
            section_title=target.get("section_title"),
            snippet=target.get("snippet"),
            image_keys=list(target.get("image_keys") or []),
            url=target.get("url"),
            domain=target.get("domain"),
        )

    async def load_window_messages(
        self,
        session_id: str,
        ctx: RequestContext,
        effective_scope: list[str],
    ) -> list[dict[str, str]]:
        """加载多轮模型上下文窗口（最多 6 轮、估算 ≤2000 Token）。

        严格遵守 D3 记忆隔离红线：
        1. 仅读取 `created_at > cleared_at` 的历史消息；
        2. 历史轮次的 `effective_scope` 必须为当前 `effective_scope` 的子集（禁止内部信息进入公开视角）；
        3. **即使权限范围未变**，也批量核验历史 `assistant` 轮次引用的全部 `source_doc_refs`：
           只要任一关联文档已被撤回、禁用、过期、换版或转为当前不可见，整轮（含成对 user 与 assistant）
           均不得进入模型上下文！
        """
        try:
            session_doc = await self.get_owned_session(session_id, ctx)
            query: dict[str, Any] = {"session_id": session_id}
            if session_doc.get("cleared_at") is not None:
                query["created_at"] = {"$gt": session_doc["cleared_at"]}

            cursor = self.mongo.chat_messages.find(query).sort("created_at", -1).limit(24)
            recent_desc = await cursor.to_list(length=24)
            recent = list(reversed(recent_desc))
        except BusinessError:
            raise
        except Exception as error:  # noqa: BLE001 - MongoDB 超时按 M06 降级为空历史继续单轮回答
            logger.bind(session_id=session_id, error_type=type(error).__name__).error(
                "读取多轮会话记忆失败，降级为单轮模式"
            )
            return []

        if not recent:
            return []

        # 将消息按 (user, assistant) 配对成轮次，便于按轮整组过滤与裁剪
        turns: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
        idx = 0
        while idx < len(recent):
            cur = recent[idx]
            if cur.get("role") == "user":
                nxt = recent[idx + 1] if idx + 1 < len(recent) and recent[idx + 1].get("role") == "assistant" else None
                turns.append((cur, nxt))
                idx += 2 if nxt is not None else 1
            else:
                turns.append((None, cur))
                idx += 1

        # 收集所有历史 assistant 引用的 doc_id，一次性查 MySQL 复核
        all_doc_ids: set[int] = set()
        for _, assistant_msg in turns:
            if not assistant_msg:
                continue
            for ref in assistant_msg.get("source_doc_refs") or []:
                if ref.get("doc_id") is not None:
                    all_doc_ids.add(int(ref["doc_id"]))
            for cit in assistant_msg.get("citations") or []:
                if cit.get("source") == "kb" and cit.get("doc_id") is not None:
                    all_doc_ids.add(int(cit["doc_id"]))

        live_docs = await verify_live_doc_refs(self.db, all_doc_ids, effective_scope)
        current_scope_set = set(effective_scope)

        safe_turns: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
        for user_msg, assistant_msg in turns:
            if assistant_msg is not None:
                # 规则 1：权限范围隔离（例如历史轮次含 internal，当前视角仅 public，整轮排除）
                msg_scope = set(assistant_msg.get("effective_scope") or ["public"])
                if not msg_scope.issubset(current_scope_set):
                    continue
                # 规则 2：同范围下，若任一历史来源文档已撤回/过期/换版/转内部，整轮排除
                refs = list(assistant_msg.get("source_doc_refs") or [])
                if not refs:
                    refs = [
                        {"doc_id": c["doc_id"], "version": c.get("version")}
                        for c in (assistant_msg.get("citations") or [])
                        if c.get("source") == "kb" and c.get("doc_id") is not None
                    ]
                revoked = False
                for ref in refs:
                    doc_id = ref.get("doc_id")
                    ver = ref.get("version")
                    doc = live_docs.get(int(doc_id)) if doc_id is not None else None
                    if doc is None or (ver is not None and doc.current_version != ver):
                        revoked = True
                        break
                if revoked:
                    continue
            safe_turns.append((user_msg, assistant_msg))

        # 仅保留最近 6 轮且总估算 Token <= 2000
        selected: list[dict[str, str]] = []
        used_tokens = 0
        for user_msg, assistant_msg in reversed(safe_turns[-_MAX_WINDOW_TURNS:]):
            turn_msgs: list[dict[str, str]] = []
            turn_tokens = 0
            for m in (user_msg, assistant_msg):
                if m is not None and m.get("content"):
                    turn_msgs.append({"role": m["role"], "content": m["content"]})
                    turn_tokens += _estimate_tokens(m["content"])
            if selected and used_tokens + turn_tokens > _MAX_WINDOW_TOKENS:
                break
            selected = turn_msgs + selected
            used_tokens += turn_tokens
        return selected

    async def save_turn(
        self,
        *,
        session_id: str,
        ctx: RequestContext,
        user_query: str,
        assistant_message_id: str,
        assistant_content: str,
        effective_scope: list[str],
        intent: str,
        rewritten_query: str | None,
        web_search_enabled: bool,
        source_type: str,
        source_doc_refs: list[dict[str, Any]],
        citations: list[dict[str, Any]],
        graph_context: list[dict[str, Any]],
        self_check_passed: bool,
        verification_warning: str | None,
        latency_ms: int,
        trace_id: str,
    ) -> None:
        """原子持久化一轮 user + assistant 消息及不可变引用快照，并首轮自动填充会话标题。"""
        now = _utcnow()
        assistant_time = _utcnow()
        user_msg = {
            "message_id": f"msg_u_{uuid4().hex[:12]}",
            "session_id": session_id,
            "client_type": ctx.client_type,
            "visitor_id": ctx.visitor_id if ctx.client_type == "c_end" else None,
            "user_id": ctx.user_id if ctx.client_type == "b_end" else None,
            "role": "user",
            "content": user_query,
            "effective_scope": effective_scope,
            "trace_id": trace_id,
            "created_at": now,
        }
        assistant_msg = {
            "message_id": assistant_message_id,
            "session_id": session_id,
            "client_type": ctx.client_type,
            "visitor_id": ctx.visitor_id if ctx.client_type == "c_end" else None,
            "user_id": ctx.user_id if ctx.client_type == "b_end" else None,
            "role": "assistant",
            "content": assistant_content,
            "effective_scope": effective_scope,
            "intent": intent,
            "rewritten_query": rewritten_query,
            "web_search_enabled": web_search_enabled,
            "source_type": source_type,
            "source_doc_refs": source_doc_refs,
            "citations": citations,
            "graph_context": graph_context,
            "self_check_passed": self_check_passed,
            "verification_warning": verification_warning,
            "latency_ms": latency_ms,
            "trace_id": trace_id,
            "created_at": assistant_time,
        }
        await self.mongo.chat_messages.insert_many([user_msg, assistant_msg])

        # 首次对话自动取用户提问前 20 字作为会话标题（零额外模型开销）
        cleaned_query = user_query.strip().replace("\n", " ")
        auto_title = (cleaned_query[:20] + "…") if len(cleaned_query) > 20 else (cleaned_query or DEFAULT_SESSION_TITLE)
        await self.mongo.chat_sessions.update_one(
            {"session_id": session_id, "title": {"$in": [DEFAULT_SESSION_TITLE, "新对话"]}},
            {"$set": {"title": auto_title}},
        )
        await self.mongo.chat_sessions.update_one(
            {"session_id": session_id},
            {"$inc": {"message_count": 2}, "$set": {"updated_at": now}},
        )

    async def get_message_with_context_for_audit(
        self, message_id: str, max_prior_messages: int = 12
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """供 M08 反馈审计读取完整不可变快照与前序上下文（忽略 `cleared_at` 与 `is_deleted`）。"""
        msg = await self.mongo.chat_messages.find_one({"message_id": message_id})
        if msg is None:
            return None, []
        cursor = (
            self.mongo.chat_messages.find(
                {
                    "session_id": msg["session_id"],
                    "created_at": {"$lte": msg["created_at"]},
                }
            )
            .sort("created_at", -1)
            .limit(max_prior_messages + 1)
        )
        history_desc = await cursor.to_list(length=max_prior_messages + 1)
        prior = [m for m in reversed(history_desc) if m["message_id"] != message_id]
        return msg, prior
