"""M05 LangGraph 状态图 Schema 定义模块。

所属模块：M05 智能问答引擎（Graph State 层，对应 docs/specs/M05 §4.1）
核心职责：
    - 定义强类型 `RetrievedChunk`、`GraphFact` 及主状态字典 `QAState`，
      统一承载双端权限上下文、多轮滑窗记忆、意图路由结果、混合检索候选、
      RRF/精排结果、MCP 联网结果、回答正文与非阻塞自校验结果。
核心对外导出：
    - `RetrievedChunk`
    - `GraphFact`
    - `QAState`
"""

from typing import Any, Literal, TypedDict


class RetrievedChunk(TypedDict, total=False):
    """Milvus 混合检索召回的单条文本切片结构。"""

    chunk_id: str
    doc_id: int
    version: int
    visibility: str
    category: str
    destination_path: str
    doc_title: str
    section_title: str
    content: str
    image_keys: list[str]
    dense_score: float
    bm25_score: float
    rrf_score: float
    rerank_score: float


class GraphFact(TypedDict, total=False):
    """Neo4j 1~2 跳子图检索召回的单条合规旅游关系事实。"""

    source_name: str
    rel_type: str
    target_name: str
    doc_id: int
    version: int
    visibility: str
    category: str
    destination_path: str
    doc_title: str
    text: str


class QAState(TypedDict, total=False):
    """M05 LangGraph 主状态字典（完整覆盖 M05 §4.1 字段契约）。"""

    # 请求与身份上下文（服务端强注入）
    trace_id: str
    session_id: str
    message_id: str
    client_type: Literal["c_end", "b_end"]
    visitor_id: str | None
    user_id: int | None
    effective_scope: list[str]
    epoch_before: int
    web_search_enabled: bool
    strict_verify: bool

    # 输入与筛选
    query: str
    filters: dict[str, Any]
    history_messages: list[dict[str, str]]

    # 意图与改写
    _routed: bool
    intent: Literal["chitchat", "travel_qa", "realtime"]
    needs_route_search: bool
    need_rewrite: bool
    rewritten_query: str
    query_entities: list[str]

    # 混合检索与精排
    kb_candidates: list[RetrievedChunk]
    graph_facts: list[GraphFact]
    reranked_citations: list[dict[str, Any]]
    graph_context: list[dict[str, Any]]
    source_doc_refs: list[dict[str, Any]]
    top_score: float
    max_dense_cosine: float
    hit_kb: bool
    rerank_degraded: bool

    # 联网搜索
    web_results: list[dict[str, Any]]
    web_rate_limited: bool
    route_search_query: str

    # 最终输出与自校验
    source_type: Literal["kb", "web", "hybrid", "none"]
    answer: str
    citations: list[dict[str, Any]]
    self_check_passed: bool
    verification_warning: str | None
    generation_mode: Literal["chitchat", "kb", "web", "refuse"]
    refuse_reason: str | None
    start_time_ms: int
