"""M05 双路混合检索、MySQL 实时二次核验与 RRF/Rerank 融合门控模块。

所属模块：M05 智能问答引擎（Retrieval & Rerank 层，对应 docs/specs/M05 §4.2 节点 5~6）
核心职责：
    - 构造严格的 Milvus 2.5+ 标量过滤表达式（可见性、启停、有效期、精确目的地路径前缀与品类）。
    - 执行 Milvus 2.5+ 稠密向量（BGE-M3 1024d）+ 原生中文 BM25（`sparse_vector` 直接传原始文本）双路召回，
      并与 Neo4j 1~2 跳逐跳权限过滤子图检索并行执行。
    - 落实 P0-01/02：精排前批量查询 MySQL `kb_document`，按 `Asia/Shanghai` 时区核验
      `is_deleted=0`、`is_enabled=1`、`parse_status='ready'`、`visibility in effective_scope`、有效期及
      `candidate.version == doc.current_version`，无法确认权限一律排除（Fail-Closed），必要时补取 1 次。
    - 落实 RRF 融合（k=60）、Reranker 精排及 D5 降级策略：Reranker 不可用时禁止硬编码 0.50，
      改以独立相关性判据 `max_dense_cosine >= RERANK_FALLBACK_DENSE_THRESHOLD` 决定是否命中。
核心对外导出：
    - `build_milvus_filter_expr`
    - `milvus_hybrid_retrieve`
    - `neo4j_subgraph_retrieve`
    - `verify_candidates_against_mysql`
    - `rrf_fuse_chunks`
    - `rerank_and_gate`
"""

import asyncio
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.milvus import get_milvus_client
from app.db.neo4j import get_neo4j_driver
from app.graph.state import GraphFact, RetrievedChunk
from app.models.document import KbDocument
from app.providers.base import EmbeddingModel, RerankModel, RerankUnavailableError

_SHANGHAI = ZoneInfo("Asia/Shanghai")

_MILVUS_OUTPUT_FIELDS = [
    "chunk_id",
    "doc_id",
    "version",
    "visibility",
    "category",
    "destination_path",
    "doc_title",
    "section_title",
    "content",
    "image_keys",
]

# 仅允许景区/地名地理关系与特产美食推荐关系（红线 5 / docs/specs/00 §4.3）
_NEO4J_SUBGRAPH_CYPHER = """
MATCH (e:TravelEntity)
WHERE e.name IN $entities
MATCH p = (e)-[rels:LOCATED_IN|NEAR_BY|RECOMMENDS*1..2]-(target:TravelEntity)
WHERE ALL(r IN relationships(p) WHERE
    r.visibility IN $effective_scope
    AND r.is_enabled = true
    AND r.valid_from_ts <= $now_ts
    AND r.valid_to_ts >= $now_ts
    AND ($category IS NULL OR r.category = $category)
    AND ($dest_prefix IS NULL OR r.destination_path = $dest_prefix OR r.destination_path STARTS WITH ($dest_prefix + '/'))
)
UNWIND relationships(p) AS rel
WITH DISTINCT rel
RETURN
    startNode(rel).name AS source_name,
    type(rel) AS rel_type,
    endNode(rel).name AS target_name,
    rel.doc_id AS doc_id,
    rel.version AS version,
    rel.visibility AS visibility,
    rel.category AS category,
    rel.destination_path AS destination_path,
    coalesce(rel.doc_title, '') AS doc_title
LIMIT 15
"""


def _escape_milvus_str(val: str) -> str:
    """转义 Milvus 标量表达式字符串中的双引号与反斜杠，防止过滤表达式注入。"""
    return val.replace("\\", "\\\\").replace('"', '\\"')


def build_milvus_filter_expr(
    effective_scope: list[str],
    now_ts: int,
    destination_path: str | None = None,
    category: str | None = None,
    excluded_doc_ids: set[int] | None = None,
) -> str:
    """构造强制带服务端权限与有效期约束的 Milvus 过滤表达式（红线 1）。

    参数:
        effective_scope: 服务端计算的有效可见性列表，如 `["public"]` 或 `["public", "internal"]`。
        now_ts: 当前 Unix 时间戳（秒）。
        destination_path: 可选目的地路径前缀，严格按精确匹配或斜杠子路径匹配。
        category: 可选五大旅游品类枚举。
        excluded_doc_ids: 补取阶段需要排除的失效 `doc_id` 集合。
    返回值:
        str: Milvus 标量过滤表达式字符串。
    """
    scope_literals = ", ".join(f'"{_escape_milvus_str(s)}"' for s in effective_scope)
    clauses = [
        f"visibility in [{scope_literals}]",
        "is_enabled == true",
        f"valid_from_ts <= {int(now_ts)}",
        f"valid_to_ts >= {int(now_ts)}",
    ]
    if destination_path:
        dest_esc = _escape_milvus_str(destination_path.rstrip("/"))
        # 严格区分精确相等与斜杠子路径，避免 "/云南/大理" 误匹配 "/云南/大理州"
        clauses.append(f'(destination_path == "{dest_esc}" or destination_path like "{dest_esc}/%")')
    if category:
        cat_esc = _escape_milvus_str(category)
        clauses.append(f'category == "{cat_esc}"')
    if excluded_doc_ids:
        ids_str = ", ".join(str(int(i)) for i in sorted(excluded_doc_ids))
        clauses.append(f"not (doc_id in [{ids_str}])")
    return " and ".join(clauses)


def _extract_milvus_hits(raw_result: Any, score_field: str) -> list[RetrievedChunk]:
    """将 `MilvusClient.search` 返回的嵌套结构标准化为 `RetrievedChunk` 列表。"""
    if not raw_result:
        return []
    first_batch = raw_result[0] if isinstance(raw_result, list) and raw_result else []
    chunks: list[RetrievedChunk] = []
    for hit in first_batch:
        # PyMilvus 2.5 的 Hit 实现 Mapping，限定为 dict 会丢失 MySQL 核验所需的文档信息。
        if not isinstance(hit, Mapping):
            continue
        entity = hit.get("entity", hit)
        score = float(hit.get("distance", hit.get("score", 0.0)))
        chunk: RetrievedChunk = {
            "chunk_id": str(entity.get("chunk_id") or hit.get("chunk_id") or hit.get("id", "")),
            "doc_id": int(entity.get("doc_id", 0)),
            "version": int(entity.get("version", 1)),
            "visibility": str(entity.get("visibility", "public")),
            "category": str(entity.get("category", "")),
            "destination_path": str(entity.get("destination_path", "")),
            "doc_title": str(entity.get("doc_title", "")),
            "section_title": str(entity.get("section_title", "")),
            "content": str(entity.get("content", "")),
            "image_keys": list(entity.get("image_keys") or []),
            score_field: score,
        }
        chunks.append(chunk)
    return chunks


async def milvus_hybrid_retrieve(
    *,
    query: str,
    embedding_model: EmbeddingModel,
    effective_scope: list[str],
    now_ts: int,
    destination_path: str | None = None,
    category: str | None = None,
    excluded_doc_ids: set[int] | None = None,
    limit: int = 20,
    milvus_client=None,
) -> tuple[list[RetrievedChunk], list[RetrievedChunk]]:
    """执行 Milvus 2.5+ 稠密向量 + 原生中文 BM25 双路检索。

    稠密路使用 `EmbeddingModel.aembed_query()` 获取 1024 维向量；
    稀疏路直接将原始中文 `query` 传入 `sparse_vector`，由 Milvus 2.5+ 内置 BM25 Function 自动分词匹配。

    返回值:
        tuple[list[RetrievedChunk], list[RetrievedChunk]]: `(dense_hits, bm25_hits)`。
    """
    settings = get_settings()
    client = milvus_client if milvus_client is not None else get_milvus_client()
    filter_expr = build_milvus_filter_expr(
        effective_scope=effective_scope,
        now_ts=now_ts,
        destination_path=destination_path,
        category=category,
        excluded_doc_ids=excluded_doc_ids,
    )

    dense_vec = await embedding_model.aembed_query(query)

    def _search_dense() -> Any:
        return client.search(
            collection_name=settings.MILVUS_COLLECTION,
            data=[dense_vec],
            anns_field="dense_vector",
            filter=filter_expr,
            limit=limit,
            output_fields=_MILVUS_OUTPUT_FIELDS,
            search_params={"metric_type": "COSINE", "params": {"ef": 64}},
        )

    def _search_bm25() -> Any:
        # Milvus 2.5+ 原生 BM25 Function 检索：data 直接传原始字符串，无需外部稀疏编码
        return client.search(
            collection_name=settings.MILVUS_COLLECTION,
            data=[query],
            anns_field="sparse_vector",
            filter=filter_expr,
            limit=limit,
            output_fields=_MILVUS_OUTPUT_FIELDS,
            search_params={"metric_type": "BM25"},
        )

    dense_raw, bm25_raw = await asyncio.gather(
        asyncio.to_thread(_search_dense),
        asyncio.to_thread(_search_bm25),
        return_exceptions=True,
    )

    dense_hits: list[RetrievedChunk] = []
    bm25_hits: list[RetrievedChunk] = []
    if isinstance(dense_raw, Exception):
        logger.warning("Milvus 稠密检索异常: {}", dense_raw)
    else:
        dense_hits = _extract_milvus_hits(dense_raw, "dense_score")

    if isinstance(bm25_raw, Exception):
        logger.warning("Milvus BM25 稀疏检索异常，降级为纯稠密路: {}", bm25_raw)
    else:
        bm25_hits = _extract_milvus_hits(bm25_raw, "bm25_score")

    if isinstance(dense_raw, Exception) and isinstance(bm25_raw, Exception):
        raise dense_raw
    return dense_hits, bm25_hits


async def neo4j_subgraph_retrieve(
    *,
    entities: list[str],
    effective_scope: list[str],
    now_ts: int,
    destination_path: str | None = None,
    category: str | None = None,
    neo4j_driver=None,
) -> list[GraphFact]:
    """执行 Neo4j 1~2 跳子图检索（逐跳强制校验可见性、启停与有效期，失败自动降级返回空）。"""
    cleaned_entities = [e.strip() for e in entities if e and e.strip()][:5]
    if not cleaned_entities:
        return []

    try:
        driver = neo4j_driver if neo4j_driver is not None else get_neo4j_driver()
        async with driver.session() as session:
            result = await session.run(
                _NEO4J_SUBGRAPH_CYPHER,
                entities=cleaned_entities,
                effective_scope=effective_scope,
                now_ts=int(now_ts),
                category=category,
                dest_prefix=destination_path.rstrip("/") if destination_path else None,
            )
            records = await result.data()
    except Exception as exc:
        # 降级规则：Neo4j 故障不阻断问答，无缝退回纯 Milvus 向量检索
        logger.warning("Neo4j 子图检索失败，已降级为空: {}", exc)
        return []

    facts: list[GraphFact] = []
    seen_keys: set[tuple] = set()
    for row in records:
        doc_id = row.get("doc_id")
        version = row.get("version")
        if doc_id is None:
            continue
        key = (row.get("source_name"), row.get("rel_type"), row.get("target_name"), int(doc_id), int(version or 1))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        doc_title = row.get("doc_title") or f"文档#{doc_id}"
        text = f"{row['source_name']} -[{row['rel_type']}]-> {row['target_name']}[文档:{doc_title}]"
        facts.append(
            {
                "source_name": str(row["source_name"]),
                "rel_type": str(row["rel_type"]),
                "target_name": str(row["target_name"]),
                "doc_id": int(doc_id),
                "version": int(version or 1),
                "visibility": str(row.get("visibility", "public")),
                "category": str(row.get("category", "")),
                "destination_path": str(row.get("destination_path", "")),
                "doc_title": str(doc_title),
                "text": text,
            }
        )
    return facts


async def verify_candidates_against_mysql(
    db: AsyncSession,
    dense_hits: list[RetrievedChunk],
    bm25_hits: list[RetrievedChunk],
    graph_facts: list[GraphFact],
    effective_scope: list[str],
) -> tuple[list[RetrievedChunk], list[RetrievedChunk], list[GraphFact], set[int]]:
    """P0-01/02 MySQL 实时批量二次核验（精排与生成前的必经安全关卡）。

    一次性批量查询候选涉及的所有 `kb_document`，逐条核验：
    `is_deleted=0`、`is_enabled=1`、`parse_status='ready'`、`visibility in effective_scope`、
    `Asia/Shanghai` 时区有效期，以及 `candidate.version == doc.current_version`。
    图谱事实在按实体分组前逐条核验；无法确认权限时一律 Fail-Closed 排除。

    返回值:
        tuple: `(valid_dense, valid_bm25, valid_graph_facts, rejected_doc_ids)`。
    """
    doc_ids: set[int] = set()
    for c in dense_hits:
        doc_ids.add(int(c["doc_id"]))
    for c in bm25_hits:
        doc_ids.add(int(c["doc_id"]))
    for g in graph_facts:
        doc_ids.add(int(g["doc_id"]))

    if not doc_ids:
        return [], [], [], set()

    today = datetime.now(_SHANGHAI).date()
    scope_set = set(effective_scope)
    try:
        docs = list(await db.scalars(select(KbDocument).where(KbDocument.id.in_(doc_ids))))
    except Exception as exc:
        # Fail-Closed：MySQL 核验异常时绝不放行未确认权限的候选
        logger.error("MySQL 实时权限核验失败，已 Fail-Closed 排除全部候选: {}", exc)
        return [], [], [], doc_ids

    valid_doc_map: dict[int, KbDocument] = {}
    for doc in docs:
        if (
            not doc.is_deleted
            and doc.is_enabled
            and doc.parse_status == "ready"
            and doc.visibility in scope_set
            and doc.valid_from <= today
            and (doc.valid_to is None or doc.valid_to >= today)
        ):
            valid_doc_map[doc.id] = doc

    rejected_doc_ids: set[int] = set()

    def _chunk_ok(c: RetrievedChunk) -> bool:
        doc = valid_doc_map.get(int(c["doc_id"]))
        if doc is None or int(c.get("version", -1)) != doc.current_version:
            rejected_doc_ids.add(int(c["doc_id"]))
            return False
        # 回填 MySQL 最新元数据（防止异步同步窗口期标题/可见性陈旧）
        c["visibility"] = doc.visibility
        if not c.get("doc_title"):
            c["doc_title"] = doc.title
        return True

    def _fact_ok(g: GraphFact) -> bool:
        doc = valid_doc_map.get(int(g["doc_id"]))
        if doc is None or int(g.get("version", -1)) != doc.current_version:
            rejected_doc_ids.add(int(g["doc_id"]))
            return False
        return True

    valid_dense = [c for c in dense_hits if _chunk_ok(c)]
    valid_bm25 = [c for c in bm25_hits if _chunk_ok(c)]
    valid_facts = [g for g in graph_facts if _fact_ok(g)]
    return valid_dense, valid_bm25, valid_facts, rejected_doc_ids


def rrf_fuse_chunks(
    dense_hits: list[RetrievedChunk],
    bm25_hits: list[RetrievedChunk],
    *,
    k: int = 60,
    top_k: int = 20,
) -> list[RetrievedChunk]:
    """对核验通过的稠密路与 BM25 稀疏路切片执行 RRF 倒数排名融合（默认 k=60）。"""
    merged: dict[str, RetrievedChunk] = {}
    scores: dict[str, float] = defaultdict(float)

    for rank, item in enumerate(dense_hits, start=1):
        cid = item["chunk_id"]
        scores[cid] += 1.0 / (k + rank)
        if cid not in merged:
            merged[cid] = dict(item)
        else:
            merged[cid]["dense_score"] = max(
                float(merged[cid].get("dense_score", 0.0)),
                float(item.get("dense_score", 0.0)),
            )

    for rank, item in enumerate(bm25_hits, start=1):
        cid = item["chunk_id"]
        scores[cid] += 1.0 / (k + rank)
        if cid not in merged:
            merged[cid] = dict(item)
        else:
            merged[cid]["bm25_score"] = max(
                float(merged[cid].get("bm25_score", 0.0)),
                float(item.get("bm25_score", 0.0)),
            )

    fused: list[RetrievedChunk] = []
    for cid, chunk in merged.items():
        chunk["rrf_score"] = round(scores[cid], 6)
        fused.append(chunk)

    fused.sort(key=lambda x: (x.get("rrf_score", 0.0), x.get("dense_score", 0.0)), reverse=True)
    return fused[:top_k]


def _group_verified_graph_facts(graph_facts: list[GraphFact], max_groups: int = 5) -> list[dict[str, Any]]:
    """将已逐条核验通过的图谱三元组按源实体分组，形成最多 5 条可供精排的图谱文本块。"""
    grouped: dict[str, list[GraphFact]] = defaultdict(list)
    for fact in graph_facts:
        grouped[fact["source_name"]].append(fact)

    blocks: list[dict[str, Any]] = []
    for entity_name, items in list(grouped.items())[:max_groups]:
        lines = [f["text"] for f in items]
        blocks.append(
            {
                "entity": entity_name,
                "text": "\n".join(lines),
                "facts": items,
            }
        )
    return blocks


async def rerank_and_gate(
    *,
    query: str,
    fused_chunks: list[RetrievedChunk],
    verified_graph_facts: list[GraphFact],
    rerank_model: RerankModel,
    settings: Settings | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """执行 Reranker 精排、命中门控与 D5 降级逻辑。

    返回值字典包含：
    `reranked_citations`、`graph_context`、`source_doc_refs`、`top_score`、`max_dense_cosine`、`hit_kb`、`rerank_degraded`。
    """
    cfg = settings or get_settings()
    max_dense_cosine = max((float(c.get("dense_score", 0.0)) for c in fused_chunks), default=0.0)

    if not fused_chunks and not verified_graph_facts:
        return {
            "reranked_citations": [],
            "graph_context": [],
            "source_doc_refs": [],
            "top_score": 0.0,
            "max_dense_cosine": 0.0,
            "hit_kb": False,
            "rerank_degraded": False,
        }

    graph_blocks = _group_verified_graph_facts(verified_graph_facts, max_groups=5)
    # 精排输入序列：[0..len(fused_chunks)-1] 为文本切片，后续为图谱分组块
    docs_for_rerank: list[str] = [c["content"] for c in fused_chunks] + [b["text"] for b in graph_blocks]

    reranked_chunks: list[tuple[RetrievedChunk, float]] = []
    selected_graph_facts: list[GraphFact] = []
    rerank_degraded = False

    try:
        rerank_results = await rerank_model.arerank(query, docs_for_rerank, top_n=min(top_n, len(docs_for_rerank)))
        chunk_count = len(fused_chunks)
        for rr in rerank_results:
            if 0 <= rr.index < chunk_count:
                reranked_chunks.append((fused_chunks[rr.index], float(rr.score)))
            elif chunk_count <= rr.index < len(docs_for_rerank):
                block = graph_blocks[rr.index - chunk_count]
                selected_graph_facts.extend(block["facts"])
    except (RerankUnavailableError, Exception) as exc:
        # D5 降级规则：保留 RRF Top-5，严禁赋予固定 0.50 命中分，改用独立稠密余弦判据
        logger.warning("Reranker 不可用，启用 D5 独立相关性判据降级: {}", exc)
        rerank_degraded = True
        reranked_chunks = [(c, float(c.get("dense_score", 0.0))) for c in fused_chunks[:top_n]]
        selected_graph_facts = verified_graph_facts[:5]

    # 构建标准化引用列表（从 1 开始连续编号）
    citations: list[dict[str, Any]] = []
    for idx, (chunk, score) in enumerate(reranked_chunks[:top_n], start=1):
        citations.append(
            {
                "index": idx,
                "source": "kb",
                "doc_id": int(chunk["doc_id"]),
                "version": int(chunk.get("version", 1)),
                "doc_title": chunk.get("doc_title", ""),
                "visibility": chunk.get("visibility", "public"),
                "category": chunk.get("category", ""),
                "destination_path": chunk.get("destination_path", ""),
                "section_title": chunk.get("section_title", ""),
                "chunk_id": chunk.get("chunk_id", ""),
                "snippet": chunk.get("content", ""),
                "image_keys": list(chunk.get("image_keys") or []),
                "score": round(score, 4),
            }
        )

    # 若未在精排中选中图谱块但有合规图谱事实，保留最多 5 条作为补充上下文
    final_graph_facts = (selected_graph_facts or verified_graph_facts)[:5]
    graph_context = [
        {
            "text": g["text"],
            "doc_id": int(g["doc_id"]),
            "version": int(g.get("version", 1)),
            "visibility": g.get("visibility", "public"),
        }
        for g in final_graph_facts
    ]

    # 汇总全部来源 (doc_id, version) 去重集合，供 D3 记忆隔离与 P0-03 缓存复核使用
    ref_set: set[tuple[int, int]] = set()
    for c in citations:
        ref_set.add((int(c["doc_id"]), int(c["version"])))
    for g in graph_context:
        ref_set.add((int(g["doc_id"]), int(g["version"])))
    source_doc_refs = [{"doc_id": d, "version": v} for d, v in sorted(ref_set)]

    if rerank_degraded:
        top_score = round(max_dense_cosine, 4)
        # D5：仅当存在切片且主路稠密余弦最高分达标时判命中
        hit_kb = bool(citations) and max_dense_cosine >= cfg.RERANK_FALLBACK_DENSE_THRESHOLD
    else:
        all_scores = [c["score"] for c in citations]
        top_score = max(all_scores) if all_scores else 0.0
        hit_kb = (bool(citations) or bool(graph_context)) and top_score >= cfg.RERANK_THRESHOLD

    return {
        "reranked_citations": citations,
        "graph_context": graph_context,
        "source_doc_refs": source_doc_refs,
        "top_score": top_score,
        "max_dense_cosine": round(max_dense_cosine, 4),
        "hit_kb": hit_kb,
        "rerank_degraded": rerank_degraded,
    }
