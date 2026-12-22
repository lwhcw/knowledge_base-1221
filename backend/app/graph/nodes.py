"""M05 LangGraph 编排节点集合模块。

所属模块：M05 智能问答引擎（Graph Nodes 层，对应 docs/specs/M05 §4.2）
核心职责：
    - 实现意图路由（`route_intent_node`）、多轮指代改写（`rewrite_node`）、双路混合检索
      （`hybrid_retrieve_node`）、MySQL 实时核验与融合精排（`fuse_rerank_node`）、
      实时与路线门控（`realtime_check_node`）、MCP 联网搜索（`web_search_node`）及
      生成模式准备节点（`prepare_generation_node`）。
    - 通过运行期依赖容器 `QAGraphDeps` 注入 MySQL 会话、M09 Provider 工厂、C 端联网限流回调
      与 SSE 状态事件队列，做到业务节点零厂商 SDK 依赖且极易单元测试。
核心对外导出：
    - `QAGraphDeps`
    - `make_qa_nodes`
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.graph.prompts import (
    CHITCHAT_FAST_WORDS,
    build_rewrite_messages,
    build_route_messages,
)
from app.graph.retriever import (
    milvus_hybrid_retrieve,
    neo4j_subgraph_retrieve,
    rerank_and_gate,
    rrf_fuse_chunks,
    verify_candidates_against_mysql,
)
from app.graph.state import QAState
from app.providers.factory import ProviderFactory

# 轻量规则辅助识别强实时与路线规划信号（当轻量 LLM 异常降级时兜底）
_REALTIME_KEYWORDS = (
    "天气", "下雨", "气温", "客流", "排队", "余票", "还有票", "票务余量",
    "最新公告", "临时闭园", "临时闭馆", "临时调整", "提前闭馆", "暂停开放",
)
# 单问常规闭馆时间可查资料，询问特定时点的实际状态则需要核实。
_LIVE_TIME = re.compile(r"现在|目前|当前|今天|今日|今晚|明天|明日|实时")
_LIVE_STATUS = re.compile(r"开放|开门|闭馆|闭园|营业|停运|调整|有效|还能用|还能进|售罄")
# “路线包含哪些景点”和“游览耗时”可由静态资料回答，避免单个名词强制触发联网。
_ROUTE_REQUEST = re.compile(
    r"怎么去|怎么走|几日游|换乘|坐什么车|从哪坐车|车程|交通耗时"
    r"|(?:规划|安排|设计|推荐).{0,12}(?:路线|线路|行程|日游)"
    r"|(?:路线|线路|行程).{0,6}(?:规划|安排|顺序)"
    r"|(?:打车|开车|坐车|乘车|公交|地铁|高铁).{0,10}(?:耗时|多久|多长时间)"
)


@dataclass
class QAGraphDeps:
    """LangGraph 节点运行期依赖容器（通过闭包绑定，避免污染可序列化 `QAState`）。"""

    db: AsyncSession
    providers: ProviderFactory
    settings: Settings
    status_sink: Callable[[str, str], Awaitable[None]] | None = None
    check_web_rate_limit: Callable[[], Awaitable[bool]] | None = None
    milvus_client: Any = None
    neo4j_driver: Any = None


def _heuristic_route(query: str, has_history: bool) -> dict[str, Any]:
    """当轻量 LLM 路由异常时的本地规则兜底，保证意图与路线识别不崩溃。"""
    q = query.strip()
    is_realtime = any(kw in q for kw in _REALTIME_KEYWORDS) or bool(
        _LIVE_TIME.search(q) and _LIVE_STATUS.search(q)
    )
    needs_route = bool(_ROUTE_REQUEST.search(q))
    pronouns = ("那里", "那边", "它", "这个", "这家", "那个", "附近")
    need_rewrite = has_history and any(p in q for p in pronouns)
    return {
        "intent": "realtime" if is_realtime else "travel_qa",
        "need_rewrite": need_rewrite,
        "needs_route_search": needs_route,
        "entities": _extract_fallback_entities(q),
    }


def _extract_fallback_entities(text: str) -> list[str]:
    """从中文问题中做轻量短语切分，作为图谱实体提取的兜底方案。"""
    tokens = re.findall(r"[\u4e00-\u9fa5]{2,8}", text)
    stop = {"什么", "怎么", "哪里", "附近", "推荐", "攻略", "旅游", "景点", "美食", "酒店", "门票", "价格"}
    result: list[str] = []
    for tok in tokens:
        if tok not in stop and tok not in result:
            result.append(tok)
        if len(result) >= 5:
            break
    return result


def _sanitize_route_query(query: str, destination_path: str | None) -> str:
    """构造仅含公开地点与路线需求的搜索词，严禁混入内部文档片段或历史内部对话（M05 §4.2 节点 8）。"""
    cleaned = query.strip()[:120]
    if destination_path:
        dest_leaf = destination_path.strip("/").split("/")[-1]
        if dest_leaf and dest_leaf not in cleaned:
            return f"{dest_leaf} {cleaned}"
    return cleaned


def make_qa_nodes(deps: QAGraphDeps) -> dict[str, Callable[[QAState], Awaitable[dict[str, Any]]]]:
    """基于依赖容器构造全部 LangGraph 异步节点函数字典。"""

    async def _emit_status(stage: str, message: str) -> None:
        if deps.status_sink is not None:
            await deps.status_sink(stage, message)

    async def route_intent_node(state: QAState) -> dict[str, Any]:
        """节点 2：意图路由（寒暄快路径 + 轻量 LLM JSON 判定 + 路线补充识别）。"""
        # 若 QAService 为执行 P0-03 热点缓存判定已预先完成路由，则直接复用结果避免重复调用 LLM
        if state.get("_routed"):
            return {}
        await _emit_status("routing", "正在理解您的问题...")
        query = state["query"].strip()
        q_norm = re.sub(r"[？?！!。,.，\s]+$", "", query).lower()
        # 快路径：短句寒暄跳过 LLM，显著降低闲聊 TTFT
        if len(q_norm) <= 6 and q_norm in CHITCHAT_FAST_WORDS:
            return {
                "intent": "chitchat",
                "need_rewrite": False,
                "needs_route_search": False,
                "query_entities": [],
                "generation_mode": "chitchat",
                "source_type": "none",
                "citations": [],
            }

        has_history = bool(state.get("history_messages"))
        light_llm = deps.providers.get_chat_model("light")
        try:
            res = await light_llm.ainvoke_json(build_route_messages(query, has_history), temperature=0.0)
            intent = res.get("intent", "travel_qa")
            if intent not in ("chitchat", "travel_qa", "realtime"):
                intent = "travel_qa"
            need_rewrite = bool(res.get("need_rewrite", False)) and has_history
            needs_route_search = bool(res.get("needs_route_search", False))
            entities = [str(e).strip() for e in (res.get("entities") or []) if str(e).strip()][:5]
        except Exception as exc:
            logger.warning("轻量 LLM 意图路由失败，切换本地规则兜底: {}", exc)
            fb = _heuristic_route(query, has_history)
            intent = fb["intent"]
            need_rewrite = fb["need_rewrite"]
            needs_route_search = fb["needs_route_search"]
            entities = fb["entities"]

        # 若问题明显包含路线/换乘关键词，确保 needs_route_search 为 True
        if intent == "travel_qa" and not needs_route_search and _ROUTE_REQUEST.search(query):
            needs_route_search = True

        update: dict[str, Any] = {
            "intent": intent,
            "need_rewrite": need_rewrite,
            "needs_route_search": needs_route_search,
            "query_entities": entities,
        }
        if intent == "chitchat":
            update["generation_mode"] = "chitchat"
            update["source_type"] = "none"
            update["citations"] = []
        return update

    async def rewrite_node(state: QAState) -> dict[str, Any]:
        """节点 4：多轮指代消解改写（无历史或无需改写时直接透传原句）。"""
        query = state["query"]
        history = state.get("history_messages") or []
        if not history or not state.get("need_rewrite"):
            entities = state.get("query_entities") or _extract_fallback_entities(query)
            return {"rewritten_query": query, "query_entities": entities[:5]}

        light_llm = deps.providers.get_chat_model("light")
        try:
            res = await light_llm.ainvoke_json(build_rewrite_messages(query, history), temperature=0.0)
            rewritten = str(res.get("rewritten_query") or query).strip() or query
            entities = [str(e).strip() for e in (res.get("entities") or []) if str(e).strip()][:5]
            if not entities:
                entities = state.get("query_entities") or _extract_fallback_entities(rewritten)
            return {"rewritten_query": rewritten, "query_entities": entities}
        except Exception as exc:
            logger.warning("多轮改写失败，退回原始问题检索: {}", exc)
            return {
                "rewritten_query": query,
                "query_entities": state.get("query_entities") or _extract_fallback_entities(query),
            }

    async def hybrid_retrieve_and_rerank_node(state: QAState) -> dict[str, Any]:
        """节点 5 + 节点 6：并行双路混合检索 → P0-01/02 MySQL 实时核验（含 1 次补取）→ RRF + Rerank + D5 降级。"""
        await _emit_status("retrieving", "正在检索掌柜知识库...")
        rewritten_query = state.get("rewritten_query") or state["query"]
        filters = state.get("filters") or {}
        effective_scope = state["effective_scope"]
        now_ts = int(filters.get("now_ts", 0))
        dest_path = filters.get("destination_path")
        category = filters.get("category")
        entities = state.get("query_entities") or []

        embed_model = deps.providers.get_embedding_model()

        async def _run_retrieve(excluded_doc_ids: set[int] | None = None):
            milvus_task = milvus_hybrid_retrieve(
                query=rewritten_query,
                embedding_model=embed_model,
                effective_scope=effective_scope,
                now_ts=now_ts,
                destination_path=dest_path,
                category=category,
                excluded_doc_ids=excluded_doc_ids,
                limit=20,
                milvus_client=deps.milvus_client,
            )
            neo4j_task = neo4j_subgraph_retrieve(
                entities=entities,
                effective_scope=effective_scope,
                now_ts=now_ts,
                destination_path=dest_path,
                category=category,
                neo4j_driver=deps.neo4j_driver,
            )
            m_res, n_res = await asyncio.gather(milvus_task, neo4j_task, return_exceptions=True)
            if isinstance(m_res, Exception):
                logger.error("Milvus 混合检索失败: {}", m_res)
                dense_h, bm25_h = [], []
                milvus_failed = True
            else:
                dense_h, bm25_h = m_res
                milvus_failed = False

            graph_f = [] if isinstance(n_res, Exception) else n_res
            return dense_h, bm25_h, graph_f, milvus_failed

        dense_hits, bm25_hits, graph_facts, milvus_failed = await _run_retrieve()
        raw_chunk_count = len(dense_hits) + len(bm25_hits)

        # 步骤 A：P0-01/02 MySQL 实时批量核验（精排前必经安全关卡）
        v_dense, v_bm25, v_facts, rejected_ids = await verify_candidates_against_mysql(
            deps.db, dense_hits, bm25_hits, graph_facts, effective_scope
        )

        # 版本切换或异步同步延迟导致有效切片不足 5 条时，排除失效文档补取 1 次
        if not milvus_failed and raw_chunk_count > 0 and rejected_ids and len(v_dense) + len(v_bm25) < 5:
            d2, b2, g2, _ = await _run_retrieve(excluded_doc_ids=rejected_ids)
            v_dense2, v_bm252, v_facts2, _ = await verify_candidates_against_mysql(
                deps.db, d2, b2, g2, effective_scope
            )
            if len(v_dense2) + len(v_bm252) > len(v_dense) + len(v_bm25):
                v_dense, v_bm25, v_facts = v_dense2, v_bm252, v_facts2

        # 步骤 B & C：RRF 融合 + Rerank 精排 + D5 独立相关性降级
        fused = rrf_fuse_chunks(v_dense, v_bm25, k=60, top_k=20)
        gate_res = await rerank_and_gate(
            query=rewritten_query,
            fused_chunks=fused,
            verified_graph_facts=v_facts,
            rerank_model=deps.providers.get_rerank_model(),
            settings=deps.settings,
            top_n=5,
        )

        return {
            "kb_candidates": fused,
            "graph_facts": v_facts,
            **gate_res,
        }

    async def realtime_check_node(state: QAState) -> dict[str, Any]:
        """节点 7：纯规则路由预备节点（决策逻辑在条件边中执行）。"""
        return {}

    async def web_search_node(state: QAState) -> dict[str, Any]:
        """节点 8：MCP 联网搜索（含 C 端联网限流检查、新鲜度策略与路线搜索词脱敏）。"""
        await _emit_status("web_searching", "正在联网检索最新旅游资讯...")
        if deps.check_web_rate_limit is not None:
            allowed = await deps.check_web_rate_limit()
            if not allowed:
                return {"web_results": [], "web_rate_limited": True}

        intent = state.get("intent", "travel_qa")
        needs_route = bool(state.get("needs_route_search", False))
        # 路线搜索仅使用脱敏后的公开地点与路线需求，严禁泄露内部文档或内部对话上下文
        if needs_route:
            search_query = _sanitize_route_query(
                state["query"], (state.get("filters") or {}).get("destination_path")
            )
        else:
            search_query = state.get("rewritten_query") or state["query"]

        freshness = "week" if intent == "realtime" else "month"
        tool = deps.providers.get_web_search_tool()
        try:
            items = await tool.asearch(search_query, top_k=5, freshness=freshness)
            web_results = [
                {
                    "title": it.title,
                    "url": it.url,
                    "snippet": it.snippet,
                    "domain": it.domain,
                    "published_at": it.published_at,
                }
                for it in items
            ]
        except Exception as exc:
            logger.warning("MCP 联网搜索失败，已降级为空: {}", exc)
            web_results = []

        return {"web_results": web_results, "web_rate_limited": False, "route_search_query": search_query}

    async def prepare_kb_node(state: QAState) -> dict[str, Any]:
        """节点 10a 预备：组装纯知识库引用列表并标记 `generation_mode="kb"`。"""
        return {
            "generation_mode": "kb",
            "source_type": "kb",
            "citations": list(state.get("reranked_citations") or []),
        }

    async def prepare_web_node(state: QAState) -> dict[str, Any]:
        """节点 10b 预备：组装纯联网或 KB+Web 混合引用列表（连续编号 `[1]..[m]`）。"""
        kb_cits = list(state.get("reranked_citations") or []) if state.get("hit_kb") else []
        web_items = list(state.get("web_results") or [])

        citations: list[dict[str, Any]] = []
        idx = 1
        for c in kb_cits:
            item = dict(c)
            item["index"] = idx
            citations.append(item)
            idx += 1

        for w in web_items:
            citations.append(
                {
                    "index": idx,
                    "source": "web",
                    "title": w.get("title", ""),
                    "url": w.get("url", ""),
                    "domain": w.get("domain", ""),
                    "snippet": w.get("snippet", ""),
                    "published_at": w.get("published_at"),
                }
            )
            idx += 1

        source_type = "hybrid" if (kb_cits and web_items) else "web"
        return {
            "generation_mode": "web",
            "source_type": source_type,
            "citations": citations,
        }

    async def prepare_refuse_node(state: QAState) -> dict[str, Any]:
        """节点 9 预备：根据未命中/关联网/限流场景确定诚实拒答引导模板。"""
        if state.get("web_rate_limited"):
            reason = "web_rate_limited"
        elif state.get("intent") == "realtime" and not state.get("web_search_enabled", True):
            reason = "realtime_web_off"
        elif not state.get("web_search_enabled", True):
            reason = "kb_miss_web_off"
        else:
            reason = "web_empty_or_failed"

        return {
            "generation_mode": "refuse",
            "refuse_reason": reason,
            "source_type": "none",
            "citations": [],
        }

    return {
        "route_intent": route_intent_node,
        "rewrite": rewrite_node,
        "hybrid_retrieve_rerank": hybrid_retrieve_and_rerank_node,
        "realtime_check": realtime_check_node,
        "web_search": web_search_node,
        "prepare_kb": prepare_kb_node,
        "prepare_web": prepare_web_node,
        "prepare_refuse": prepare_refuse_node,
    }
