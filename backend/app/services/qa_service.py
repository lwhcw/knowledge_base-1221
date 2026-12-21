"""M05 智能问答编排服务模块（SSE 流式桥接 + P0-03 热点缓存 + 分级非阻塞自校验）。

所属模块：M05 智能问答引擎（Service 层，对应 docs/specs/M05 §3~§5）
核心职责：
    - 建流前完成会话归属校验、服务端 `effective_scope` 计算与 D3 多轮滑窗记忆加载（异常返回 HTTP 4xx JSON）。
    - 落实 P0-03 热点单轮缓存：仅首轮、`not strict_verify`、`travel_qa` 且非路线规划问题读写；
      命中时必须批量复核 MySQL 来源权限/有效期/当前版本；写回前复核 `tk:cache:qa:epoch` 防过时回写，
      并按 `min(300, min_remaining_valid_seconds)` 设置动态 TTL。
    - 桥接 LangGraph 状态图规划结果与 `ChatModel.astream()` 逐 Token 流式推送，
      严格保证 `status* → meta → delta* → status(checking)? → done` 时序、`done`/`error` 互斥
      及客户端断开立即取消上游 LLM 且不落库半截回答。
    - 落实红线 5 分级非阻塞自校验：高置信 KB 命中跳过同步校验保障 `TTFT <= 2.5s`；
      中低置信 KB 或联网/混合回答流后执行轻量尾随校验，不通过仅在 `done` 返回警示文案不覆写正文。
核心对外导出：
    - `format_sse`
    - `build_qa_cache_key`
    - `QAService`
"""

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, time as dt_time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import Request
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import RequestContext, resolve_effective_scope
from app.core.trace import get_trace_id
from app.db.redis import get_redis
from app.graph.builder import build_qa_graph
from app.graph.nodes import QAGraphDeps, make_qa_nodes
from app.graph.prompts import (
    REFUSE_GUIDE_TEMPLATES,
    build_chitchat_messages,
    build_kb_answer_messages,
    build_self_check_messages,
    build_web_answer_messages,
)
from app.graph.state import QAState
from app.models.document import KbDocument
from app.providers.factory import ProviderFactory, get_provider_factory
from app.schemas.chat import BChatRequest, CChatRequest
from app.services.session_service import SessionService

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CACHE_EPOCH_KEY = "tk:cache:qa:epoch"
_DEFAULT_WARNING = "回答中部分价格、时间或细节未在来源中完全核实，请以引用原文或官方最新公告为准。"


def format_sse(event: str, data: dict[str, Any]) -> str:
    """按标准 SSE 协议序列化单帧事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def build_qa_cache_key(
    *,
    epoch: int,
    client_type: str,
    effective_scope: list[str],
    destination_path: str | None,
    category: str | None,
    query: str,
) -> str:
    """构造 P0-03 热点单轮缓存 Key（严格隔离 `epoch`、`client_type` 与 `effective_scope`）。"""
    scope_part = "_".join(sorted(set(effective_scope)))
    dest_part = (destination_path or "all").strip().rstrip("/") or "all"
    cat_part = (category or "all").strip() or "all"
    q_hash = hashlib.sha256(query.strip().lower().encode("utf-8")).hexdigest()
    return f"tk:cache:qa:{epoch}:{client_type}:{scope_part}:{dest_part}:{cat_part}:{q_hash}"


class QAService:
    """智能问答主服务：串联会话校验、热点缓存、LangGraph 检索规划、流式生成、尾随自校验与持久化。"""

    def __init__(
        self,
        db: AsyncSession,
        *,
        providers: ProviderFactory | None = None,
        redis_client=None,
        mongo_db=None,
        milvus_client=None,
        neo4j_driver=None,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.providers = providers or get_provider_factory()
        self.redis = redis_client if redis_client is not None else get_redis()
        self.session_service = SessionService(db, mongo_db=mongo_db)
        self.milvus_client = milvus_client
        self.neo4j_driver = neo4j_driver
        self.settings = settings or get_settings()

    async def _get_cache_epoch(self) -> int:
        """读取全局缓存版本号 `tk:cache:qa:epoch`，Redis 异常时降级返回 0。"""
        try:
            raw = await self.redis.get(_CACHE_EPOCH_KEY)
            return int(raw) if raw is not None else 0
        except Exception as exc:
            logger.warning("读取问答缓存 epoch 失败，降级为 0: {}", exc)
            return 0

    async def _verify_cached_refs_and_ttl(
        self,
        source_doc_refs: list[dict[str, Any]],
        effective_scope: list[str],
    ) -> tuple[bool, int]:
        """批量查 MySQL 核验缓存条目关联的全部 `(doc_id, version)`，并计算最早到期剩余秒数。

        返回值:
            tuple[bool, int]: `(是否全部合法有效, 最小剩余有效秒数；长期有效返回 300)`。
        """
        if not source_doc_refs:
            return False, 0
        doc_ids = {int(r["doc_id"]) for r in source_doc_refs if r.get("doc_id") is not None}
        if not doc_ids:
            return False, 0

        now_sh = datetime.now(_SHANGHAI)
        today = now_sh.date()
        scope_set = set(effective_scope)
        try:
            docs = list(await self.db.scalars(select(KbDocument).where(KbDocument.id.in_(doc_ids))))
        except Exception as exc:
            logger.warning("缓存命中 MySQL 复核异常，跳过缓存: {}", exc)
            return False, 0

        doc_map = {d.id: d for d in docs}
        min_remaining = 300
        for ref in source_doc_refs:
            did = int(ref["doc_id"])
            ver = ref.get("version")
            doc = doc_map.get(did)
            if (
                doc is None
                or doc.is_deleted
                or not doc.is_enabled
                or doc.parse_status != "ready"
                or doc.visibility not in scope_set
                or doc.valid_from > today
                or (doc.valid_to is not None and doc.valid_to < today)
                or (ver is not None and doc.current_version != int(ver))
            ):
                return False, 0
            if doc.valid_to is not None:
                # 有效期截至当日上海时间 23:59:59，动态 TTL 不得超过剩余有效秒数
                expire_dt = datetime.combine(doc.valid_to, dt_time(23, 59, 59), tzinfo=_SHANGHAI)
                rem = int((expire_dt - now_sh).total_seconds())
                if rem <= 0:
                    return False, 0
                min_remaining = min(min_remaining, rem)
        return True, min_remaining

    async def _try_hot_cache_hit(
        self,
        *,
        cache_key: str,
        effective_scope: list[str],
    ) -> dict[str, Any] | None:
        """查询 P0-03 热点缓存并在命中后强制回查 MySQL 复核全部来源权限与有效期。"""
        try:
            raw = await self.redis.get(cache_key)
        except Exception as exc:
            logger.warning("读取 Redis 热点缓存失败，跳过缓存: {}", exc)
            return None
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None

        refs = payload.get("source_doc_refs") or []
        valid, _ = await self._verify_cached_refs_and_ttl(refs, effective_scope)
        if not valid:
            # 来源文档已下架、转内部、过期或换版：跳过缓存走实时检索
            return None
        return payload

    async def _try_write_hot_cache(
        self,
        *,
        cache_key: str,
        epoch_before: int,
        effective_scope: list[str],
        source_doc_refs: list[dict[str, Any]],
        answer: str,
        citations: list[dict[str, Any]],
        graph_context: list[dict[str, Any]],
    ) -> None:
        """P0-03 热点缓存安全写入：复核 epoch 未变且按剩余有效期设置动态 TTL。"""
        current_epoch = await self._get_cache_epoch()
        if current_epoch != epoch_before:
            # 检索/生成期间发生文档变更，放弃写入避免旧数据回写污染新 epoch
            return
        valid, min_remaining = await self._verify_cached_refs_and_ttl(source_doc_refs, effective_scope)
        if not valid or min_remaining <= 0:
            return
        ttl = min(300, min_remaining)
        payload = {
            "answer": answer,
            "citations": citations,
            "graph_context": graph_context,
            "source_doc_refs": source_doc_refs,
            "source_type": "kb",
        }
        try:
            await self.redis.setex(cache_key, ttl, json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            logger.warning("写入 Redis 热点缓存失败（已忽略）: {}", exc)

    async def _check_c_web_rate_limit(self, ctx: RequestContext) -> bool:
        """C 端 MCP 联网前检查 5 次/分钟滑动窗口限流；B 端不受限。"""
        if ctx.client_type != "c_end":
            return True
        key = f"tk:rl:c:web:{ctx.ip}:{ctx.visitor_id}"
        allowed, _ = await SlidingWindowRateLimiter(self.redis).check_and_consume(
            key, self.settings.RATE_LIMIT_C_WEB_PER_MIN, 60
        )
        return allowed

    async def prepare_context(
        self,
        ctx: RequestContext,
        req: CChatRequest | BChatRequest,
    ) -> dict[str, Any]:
        """建流前同步校验会话归属、派生 `effective_scope` 并加载 D3 隔离后的滑窗记忆。

        建流前调用此方法可确保 `40001` / `40301` 等业务错误直接返回标准 HTTP JSON，
        满足红线 4“建流前失败返回 HTTP 错误 JSON”契约。
        """
        visibility_filter = getattr(req, "visibility_filter", "all") if ctx.client_type == "b_end" else None
        effective_scope = resolve_effective_scope(ctx, visibility_filter)

        session_doc = await self.session_service.ensure_or_create_session(
            ctx,
            req.session_id,
            default_destination_path=req.destination_path,
            default_category=req.category,
        )
        session_id = session_doc["session_id"]
        dest_path = req.destination_path or session_doc.get("default_destination_path")
        category = req.category or session_doc.get("default_category")

        # D3 多轮历史隔离：仅加载与当前 effective_scope 兼容且来源文档仍有效的历史轮次
        history_messages = await self.session_service.load_window_messages(session_id, ctx, effective_scope)
        return {
            "session_id": session_id,
            "effective_scope": effective_scope,
            "destination_path": dest_path,
            "category": category,
            "history_messages": history_messages,
        }

    async def _run_trailing_self_check(
        self,
        *,
        query: str,
        answer: str,
        citations: list[dict[str, Any]],
        graph_context: list[dict[str, Any]],
    ) -> tuple[bool, str | None]:
        """执行非阻塞尾随轻量 Groundedness 自校验（不覆写已流式正文）。"""
        light_llm = self.providers.get_chat_model("light")
        try:
            res = await light_llm.ainvoke_json(
                build_self_check_messages(query, answer, citations, graph_context),
                temperature=0.0,
            )
            passed = bool(res.get("passed", True))
            if passed:
                return True, None
            warning = str(res.get("warning_summary") or "").strip() or _DEFAULT_WARNING
            return False, warning
        except Exception as exc:
            # 自校验本身失败时不阻塞主回答，保持已输出正文并记日志
            logger.warning("尾随 SelfCheck 调用失败，已降级放行: {}", exc)
            return True, None

    async def stream_answer(
        self,
        ctx: RequestContext,
        req: CChatRequest | BChatRequest,
        prepared: dict[str, Any],
        request: Request | None = None,
    ) -> AsyncIterator[str]:
        """生成符合红线 4 契约的 SSE 字符流（`status* → meta → delta* → status(checking)? → done`）。"""
        trace_id = ctx.trace_id or get_trace_id()
        start_ms = int(time.time() * 1000)
        message_id = f"msg_a_{uuid4().hex[:12]}"
        session_id = prepared["session_id"]
        effective_scope: list[str] = prepared["effective_scope"]
        dest_path: str | None = prepared["destination_path"]
        category: str | None = prepared["category"]
        history_messages: list[dict[str, str]] = prepared["history_messages"]
        now_ts = int(time.time())
        epoch_before = await self._get_cache_epoch()

        status_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        async def _status_sink(stage: str, msg: str) -> None:
            await status_queue.put((stage, msg))

        async def _is_disconnected() -> bool:
            return bool(request is not None and await request.is_disconnected())

        deps = QAGraphDeps(
            db=self.db,
            providers=self.providers,
            settings=self.settings,
            status_sink=_status_sink,
            check_web_rate_limit=lambda: self._check_c_web_rate_limit(ctx),
            milvus_client=self.milvus_client,
            neo4j_driver=self.neo4j_driver,
        )

        try:
            initial_state: QAState = {
                "trace_id": trace_id,
                "session_id": session_id,
                "message_id": message_id,
                "client_type": ctx.client_type,
                "visitor_id": ctx.visitor_id,
                "user_id": ctx.user_id,
                "effective_scope": effective_scope,
                "epoch_before": epoch_before,
                "web_search_enabled": req.web_search_enabled,
                "strict_verify": req.strict_verify,
                "query": req.query,
                "filters": {
                    "destination_path": dest_path,
                    "category": category,
                    "now_ts": now_ts,
                },
                "history_messages": history_messages,
                "start_time_ms": start_ms,
            }

            # 步骤 1：先执行意图与路线识别（确保路线规划问题不误命中纯 KB 缓存，M05 §4.4）
            nodes = make_qa_nodes(deps)
            route_update = await nodes["route_intent"](initial_state)
            while not status_queue.empty():
                st, msg = status_queue.get_nowait()
                yield format_sse("status", {"stage": st, "message": msg})
            state: dict[str, Any] = {**initial_state, **route_update, "_routed": True}

            # 步骤 2：P0-03 热点单轮缓存查找（仅首轮 + 非严格重核 + travel_qa + 非路线问题）
            cache_eligible = (
                not history_messages
                and not req.strict_verify
                and state.get("intent") == "travel_qa"
                and not state.get("needs_route_search")
            )
            cache_key = build_qa_cache_key(
                epoch=epoch_before,
                client_type=ctx.client_type,
                effective_scope=effective_scope,
                destination_path=dest_path,
                category=category,
                query=req.query,
            )
            if cache_eligible:
                cached = await self._try_hot_cache_hit(
                    cache_key=cache_key,
                    effective_scope=effective_scope,
                )
                if cached is not None:
                    yield format_sse(
                        "meta",
                        {
                            "message_id": message_id,
                            "session_id": session_id,
                            "intent": "travel_qa",
                            "source_type": "kb",
                            "citations": cached["citations"],
                        },
                    )
                    if await _is_disconnected():
                        return
                    yield format_sse("delta", {"content": cached["answer"]})
                    latency_ms = max(1, int(time.time() * 1000) - start_ms)
                    await self.session_service.save_turn(
                        session_id=session_id,
                        ctx=ctx,
                        user_query=req.query,
                        assistant_message_id=message_id,
                        assistant_content=cached["answer"],
                        effective_scope=effective_scope,
                        intent="travel_qa",
                        rewritten_query=req.query,
                        web_search_enabled=req.web_search_enabled,
                        source_type="kb",
                        source_doc_refs=cached.get("source_doc_refs") or [],
                        citations=cached["citations"],
                        graph_context=cached.get("graph_context") or [],
                        self_check_passed=True,
                        verification_warning=None,
                        latency_ms=latency_ms,
                        trace_id=trace_id,
                    )
                    yield format_sse(
                        "done",
                        {
                            "message_id": message_id,
                            "latency_ms": latency_ms,
                            "self_check_passed": True,
                            "verification_warning": None,
                        },
                    )
                    return

            # 步骤 3：执行 LangGraph 检索/精排/联网规划子图，边执行边刷新 SSE status 事件
            if state.get("intent") != "chitchat":
                compiled_graph = build_qa_graph(deps)
                graph_task = asyncio.create_task(compiled_graph.ainvoke(state))
                try:
                    while not graph_task.done():
                        if await _is_disconnected():
                            graph_task.cancel()
                            return
                        try:
                            st, msg = await asyncio.wait_for(status_queue.get(), timeout=0.05)
                            yield format_sse("status", {"stage": st, "message": msg})
                        except asyncio.TimeoutError:
                            continue
                    state = await graph_task
                finally:
                    if not graph_task.done():
                        graph_task.cancel()
                while not status_queue.empty():
                    st, msg = status_queue.get_nowait()
                    yield format_sse("status", {"stage": st, "message": msg})

            # 步骤 4：下发 meta 事件并流式推送正文 delta
            mode = state.get("generation_mode", "refuse")
            intent = state.get("intent", "travel_qa")
            source_type = state.get("source_type", "none")
            citations = list(state.get("citations") or [])
            graph_context = list(state.get("graph_context") or [])
            source_doc_refs = list(state.get("source_doc_refs") or [])

            if mode in ("kb", "web"):
                yield format_sse("status", {"stage": "generating", "message": "正在为您整理回答..."})

            yield format_sse(
                "meta",
                {
                    "message_id": message_id,
                    "session_id": session_id,
                    "intent": intent,
                    "source_type": source_type,
                    "citations": citations,
                },
            )

            answer_parts: list[str] = []
            if mode == "refuse":
                refuse_text = REFUSE_GUIDE_TEMPLATES.get(
                    state.get("refuse_reason") or "kb_miss_web_off",
                    REFUSE_GUIDE_TEMPLATES["kb_miss_web_off"],
                )
                if await _is_disconnected():
                    return
                answer_parts.append(refuse_text)
                yield format_sse("delta", {"content": refuse_text})
            else:
                if mode == "chitchat":
                    prompt_msgs = build_chitchat_messages(req.query, history_messages)
                elif mode == "kb":
                    route_gap = bool(state.get("needs_route_search"))
                    prompt_msgs = build_kb_answer_messages(
                        req.query,
                        citations,
                        graph_context,
                        history_messages,
                        strict_verify=req.strict_verify,
                        route_gap_notice=route_gap,
                    )
                else:
                    prompt_msgs = build_web_answer_messages(
                        req.query,
                        citations,
                        graph_context,
                        history_messages,
                        is_hybrid=(source_type == "hybrid"),
                        strict_verify=req.strict_verify,
                    )

                main_llm = self.providers.get_chat_model("main")
                stream_iter = main_llm.astream(prompt_msgs, temperature=0.1 if req.strict_verify else 0.2)
                try:
                    async for token in stream_iter:
                        if await _is_disconnected():
                            # 客户端断开：立即取消上游流式生成，绝不落库半截脏回答
                            return
                        if token:
                            answer_parts.append(token)
                            yield format_sse("delta", {"content": token})
                finally:
                    if hasattr(stream_iter, "aclose"):
                        try:
                            await stream_iter.aclose()
                        except Exception:
                            pass

            full_answer = "".join(answer_parts)

            # 步骤 5：分级非阻塞尾随自校验（红线 5）
            self_check_passed = True
            verification_warning: str | None = None
            top_score = float(state.get("top_score", 0.0))
            rerank_degraded = bool(state.get("rerank_degraded", False))
            high_conf_kb = (
                source_type == "kb"
                and not rerank_degraded
                and top_score >= self.settings.SELF_CHECK_SKIP_THRESHOLD
            )
            need_trailing_check = source_type in ("web", "hybrid") or (source_type == "kb" and not high_conf_kb)

            if need_trailing_check and full_answer.strip():
                yield format_sse("status", {"stage": "checking", "message": "正在核对来源一致性..."})
                self_check_passed, verification_warning = await self._run_trailing_self_check(
                    query=req.query,
                    answer=full_answer,
                    citations=citations,
                    graph_context=graph_context,
                )

            if await _is_disconnected():
                return

            # 步骤 6：持久化本轮消息与不可变引用快照，并按需回写 P0-03 热点缓存
            latency_ms = max(1, int(time.time() * 1000) - start_ms)
            await self.session_service.save_turn(
                session_id=session_id,
                ctx=ctx,
                user_query=req.query,
                assistant_message_id=message_id,
                assistant_content=full_answer,
                effective_scope=effective_scope,
                intent=intent,
                rewritten_query=state.get("rewritten_query") or req.query,
                web_search_enabled=req.web_search_enabled,
                source_type=source_type,
                source_doc_refs=source_doc_refs,
                citations=citations,
                graph_context=graph_context,
                self_check_passed=self_check_passed,
                verification_warning=verification_warning,
                latency_ms=latency_ms,
                trace_id=trace_id,
            )

            if cache_eligible and source_type == "kb" and self_check_passed and source_doc_refs:
                await self._try_write_hot_cache(
                    cache_key=cache_key,
                    epoch_before=epoch_before,
                    effective_scope=effective_scope,
                    source_doc_refs=source_doc_refs,
                    answer=full_answer,
                    citations=citations,
                    graph_context=graph_context,
                )

            yield format_sse(
                "done",
                {
                    "message_id": message_id,
                    "latency_ms": latency_ms,
                    "self_check_passed": self_check_passed,
                    "verification_warning": verification_warning,
                },
            )
        except asyncio.CancelledError:
            # 客户端主动取消/断流：直接向上传播或静默退出，不保存半截消息、不发 done
            return
        except BusinessError as exc:
            # 建流后业务异常：推送 error 事件后终止（与 done 严格互斥）
            yield format_sse(
                "error",
                {"code": int(exc.code), "message": exc.message, "trace_id": trace_id},
            )
        except Exception as exc:
            logger.exception("SSE 问答流式执行异常: {}", exc)
            yield format_sse(
                "error",
                {
                    "code": int(ErrorCode.MODEL_UPSTREAM_ERROR),
                    "message": "智能问答服务暂时不可用，请稍后重试",
                    "trace_id": trace_id,
                },
            )
