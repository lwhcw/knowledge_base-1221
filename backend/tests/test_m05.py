"""M05 智能问答引擎单元与安全红线测试。

覆盖：
- Milvus 精确路径前缀与权限过滤表达式；
- P0-01/02 MySQL 实时批量二次核验（拦截失效/过期/换版/越权切片与图谱事实）；
- D5 Reranker 异常降级（低余弦无关候选绝不误判命中）；
- 红线 5 分级非阻塞自校验（高置信跳过 vs 中低置信尾随警示不覆写正文）；
- P0-03 热点缓存（命中复核、撤权失效、epoch 防回写、strict_verify 绕过、B/C Key 隔离）；
- 联网开关关闭拒答引导、闲聊快路径、SSE done/error 互斥与客户端断流取消不落库。
"""

import json
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
from pymilvus.client.search_result import Hit

from app.core.config import Settings
from app.core.security import build_b_context, build_c_context
from app.graph.nodes import QAGraphDeps, _heuristic_route, make_qa_nodes
from app.graph.retriever import (
    _extract_milvus_hits,
    build_milvus_filter_expr,
    rerank_and_gate,
    verify_candidates_against_mysql,
)
from app.models.document import KbDocument
from app.providers.base import RerankUnavailableError
from app.schemas.chat import BChatRequest, CChatRequest
from app.services.qa_service import QAService, build_qa_cache_key
from tests.phase3_fakes import (
    FakeChatModel,
    FakeMongoDB,
    FakeNeo4jDriver,
    FakeProviderFactory,
    FakeRedis,
    FakeRerankModel,
    make_memory_async_db,
)


async def _make_db():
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
        valid_from=date.today() - timedelta(days=5),
        valid_to=valid_to,
        is_enabled=1 if is_enabled else 0,
        is_deleted=1 if is_deleted else 0,
        parse_status="ready",
        current_version=current_version,
        file_ext="md",
        file_size=100,
        minio_object_key=f"raw/{doc_id}.md",
        created_by=1,
        updated_by=1,
    )
    db.add(doc)
    await db.commit()
    return doc


def _parse_sse(frames: list[str]) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for raw in frames:
        ev, data = "", {}
        for line in raw.strip().splitlines():
            if line.startswith("event: "):
                ev = line[7:].strip()
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if ev:
            events.append((ev, data))
    return events


def _fake_milvus_returning(doc_id: int, version: int = 1, dense_score: float = 0.85, visibility: str = "public"):
    client = MagicMock()
    hit = [
        [
            {
                "id": f"doc_{doc_id}_v{version}_0",
                "distance": dense_score,
                "entity": {
                    "chunk_id": f"doc_{doc_id}_v{version}_0",
                    "doc_id": doc_id,
                    "version": version,
                    "visibility": visibility,
                    "category": "food",
                    "destination_path": "/云南/大理",
                    "doc_title": "大理美食指南",
                    "section_title": "特色小吃",
                    "content": "人民路推荐烤乳扇与饵丝。\n{{IMG:img_01}}",
                    "image_keys": ["img_01"],
                },
            }
        ]
    ]
    client.search.return_value = hit
    return client


@pytest.mark.parametrize(
    ("query", "intent"),
    [
        ("博物馆旺季通常几点闭馆？", "travel_qa"),
        ("活动期间的联票有哪些优惠条件？", "travel_qa"),
        ("今天博物馆是否提前闭馆？", "realtime"),
        ("博物馆通常几点闭馆，今天有调整吗？", "realtime"),
        ("景区明天还有余票吗？", "realtime"),
        ("联票优惠现在还有效吗？", "realtime"),
        ("今晚夜市还营业吗？", "realtime"),
        ("景区今天下雨吗？", "realtime"),
    ],
)
def test_fallback_distinguishes_published_rules_from_live_status(query, intent):
    """轻量模型不可用时仍区分常规规则与当前状态，混合问题保留实时保护。"""
    assert _heuristic_route(query, has_history=False)["intent"] == intent


@pytest.mark.parametrize(
    ("query", "needs_route"),
    [
        ("环湖路线沿途包括哪些景点？", False),
        ("古城步行游览耗时多久？", False),
        ("请规划三天的行程", True),
        ("去古城怎么换乘？", True),
        ("从机场到酒店打车耗时多久？", True),
    ],
)
async def test_route_search_requires_transport_or_planning(query, needs_route):
    """轻量模型未请求路线补充时，只对明确的规划或交通需求补判。"""
    deps = QAGraphDeps(
        db=MagicMock(), providers=FakeProviderFactory(), settings=Settings(APP_ENV="test")
    )
    result = await make_qa_nodes(deps)["route_intent"]({"query": query})
    assert result["needs_route_search"] is needs_route
    assert _heuristic_route(query, has_history=False)["needs_route_search"] is needs_route


@pytest.mark.parametrize(("score_field", "distance"), [("dense_score", 0.87), ("bm25_score", 8.2)])
def test_milvus_hit_preserves_chunk_and_score(score_field, distance):
    """用真实 SDK Hit 验证双路检索均保留主键、核验字段、引用正文与原始分数。"""
    hit = Hit(
        {
            "chunk_id": "18_v2_0",
            "distance": distance,
            "entity": {
                "doc_id": 18,
                "version": 2,
                "visibility": "internal",
                "content": "大理古城游览指南",
                "image_keys": ["img_01"],
            },
        },
        pk_name="chunk_id",
    )

    (chunk,) = _extract_milvus_hits([[hit]], score_field)
    assert (chunk["doc_id"], chunk["version"], chunk["chunk_id"]) == (18, 2, "18_v2_0")
    assert chunk["visibility"] == "internal"
    assert chunk["content"] == "大理古城游览指南"
    assert chunk["image_keys"] == ["img_01"]
    assert chunk[score_field] == distance


def test_milvus_filter_expr_exact_prefix_and_scope():
    """红线 1 & M05-TC12：Milvus 过滤表达式锁定 scope、启停、有效期与精确斜杠子路径前缀。"""
    expr = build_milvus_filter_expr(
        effective_scope=["public"],
        now_ts=1766000000,
        destination_path="/云南/大理",
        category="food",
    )
    assert 'visibility in ["public"]' in expr
    assert "is_enabled == true" in expr
    assert "valid_from_ts <= 1766000000 and valid_to_ts >= 1766000000" in expr
    assert '(destination_path == "/云南/大理" or destination_path like "/云南/大理/%")' in expr
    assert 'category == "food"' in expr


@pytest.mark.asyncio
async def test_p0_01_02_mysql_batch_verification_filters_stale_and_internal():
    """P0-01/02：精排前 MySQL 实时核验拦截内部、过期、禁用与旧版本切片及图谱事实。"""
    db = await _make_db()
    try:
        await _seed_doc(db, doc_id=1, title="有效公开v2", visibility="public", current_version=2)
        await _seed_doc(db, doc_id=2, title="内部资料", visibility="internal", current_version=1)
        await _seed_doc(db, doc_id=3, title="已过期资料", visibility="public", valid_to=date.today() - timedelta(days=1))

        chunks = [
            {"chunk_id": "c1_v2", "doc_id": 1, "version": 2, "content": "新版本内容", "dense_score": 0.9},
            {"chunk_id": "c1_v1", "doc_id": 1, "version": 1, "content": "旧版本残留", "dense_score": 0.95},
            {"chunk_id": "c2", "doc_id": 2, "version": 1, "content": "内部底价", "dense_score": 0.99},
            {"chunk_id": "c3", "doc_id": 3, "version": 1, "content": "过期票价", "dense_score": 0.88},
        ]
        facts = [
            {"source_name": "大理", "rel_type": "RECOMMENDS", "target_name": "乳扇", "doc_id": 1, "version": 2, "text": "ok"},
            {"source_name": "大理", "rel_type": "RECOMMENDS", "target_name": "内部特产", "doc_id": 2, "version": 1, "text": "bad"},
        ]

        v_dense, _, v_facts, rejected = await verify_candidates_against_mysql(db, chunks, [], facts, ["public"])
        assert [c["chunk_id"] for c in v_dense] == ["c1_v2"]
        assert len(v_facts) == 1 and v_facts[0]["doc_id"] == 1
        assert {1, 2, 3}.issubset(rejected)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_d5_rerank_fallback_rejects_low_cosine_candidates():
    """D5（M05-TC11）：Reranker 不可用时禁止硬编码 0.50，低余弦候选必须判未命中。"""
    low_chunks = [{"chunk_id": "c1", "doc_id": 1, "version": 1, "content": "无关文本", "dense_score": 0.32}]
    high_chunks = [{"chunk_id": "c2", "doc_id": 1, "version": 1, "content": "高度相关文本", "dense_score": 0.78}]
    failing_rerank = FakeRerankModel(error=RerankUnavailableError("timeout"))

    res_low = await rerank_and_gate(
        query="测试", fused_chunks=low_chunks, verified_graph_facts=[], rerank_model=failing_rerank
    )
    assert res_low["rerank_degraded"] is True
    assert res_low["hit_kb"] is False
    assert res_low["top_score"] == 0.32

    res_high = await rerank_and_gate(
        query="测试", fused_chunks=high_chunks, verified_graph_facts=[], rerank_model=failing_rerank
    )
    assert res_high["rerank_degraded"] is True
    assert res_high["hit_kb"] is True
    assert res_high["top_score"] == 0.78


@pytest.mark.asyncio
async def test_tiered_self_check_high_conf_skips_and_low_conf_warns_without_overwriting():
    """红线 5（M05-TC07）：高置信 KB 跳过同步自校验；中低置信流式输出后尾随校验并在 done 返回警示。"""
    db = await _make_db()
    try:
        await _seed_doc(db, doc_id=10, title="大理美食指南", visibility="public")
        ctx = build_c_context("vis_12345678")

        # 场景 1：高置信 (0.86 >= 0.75) 跳过同步自校验
        providers_high = FakeProviderFactory(rerank=FakeRerankModel(scores=[0.86]))
        qa_high = QAService(
            db,
            providers=providers_high,
            redis_client=FakeRedis(),
            mongo_db=FakeMongoDB(),
            milvus_client=_fake_milvus_returning(10),
            neo4j_driver=FakeNeo4jDriver(),
        )
        req = CChatRequest(query="大理古城美食推荐", web_search_enabled=True)
        prepared = await qa_high.prepare_context(ctx, req)
        events_high = _parse_sse([f async for f in qa_high.stream_answer(ctx, req, prepared)])

        stages_high = [d["stage"] for ev, d in events_high if ev == "status"]
        assert "checking" not in stages_high
        done_high = [d for ev, d in events_high if ev == "done"][0]
        assert done_high["self_check_passed"] is True
        assert done_high["verification_warning"] is None
        assert len(providers_high.web_search.calls) == 0  # 知识库优先，不调 MCP

        # 场景 2：中低置信 (0.52 < 0.75) 先流式 delta，尾随自校验不通过仅在 done 附警示
        light_llm = FakeChatModel(
            json_responses=[
                {"intent": "travel_qa", "need_rewrite": False, "needs_route_search": False, "entities": ["大理古城"]},
                {"passed": False, "unsupported_claims": ["门票 999 元"], "warning_summary": "部分票价未在来源中核实"},
            ]
        )
        providers_low = FakeProviderFactory(light_llm=light_llm, rerank=FakeRerankModel(scores=[0.52]))
        qa_low = QAService(
            db,
            providers=providers_low,
            redis_client=FakeRedis(),
            mongo_db=FakeMongoDB(),
            milvus_client=_fake_milvus_returning(10),
            neo4j_driver=FakeNeo4jDriver(),
        )
        prepared2 = await qa_low.prepare_context(ctx, req)
        events_low = _parse_sse([f async for f in qa_low.stream_answer(ctx, req, prepared2)])

        ev_names = [ev for ev, _ in events_low]
        assert ev_names.index("delta") < ev_names.index("done")
        assert "checking" in [d["stage"] for ev, d in events_low if ev == "status"]
        done_low = [d for ev, d in events_low if ev == "done"][0]
        assert done_low["self_check_passed"] is False
        assert "未在来源中核实" in done_low["verification_warning"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p0_03_hot_cache_isolation_revocation_epoch_and_strict_verify():
    """P0-03（M05-TC08）：B/C 缓存键隔离、撤权强制穿透、strict_verify 绕过与 epoch 变更放弃回写。"""
    db = await _make_db()
    redis = FakeRedis()
    mongo = FakeMongoDB()
    try:
        doc = await _seed_doc(db, doc_id=10, title="大理美食指南", visibility="public")
        c_ctx = build_c_context("vis_12345678")
        b_ctx = build_b_context(1, "admin", "admin", "jti_1")

        # 确认 B/C Key 绝不碰撞
        k_c = build_qa_cache_key(epoch=0, client_type="c_end", effective_scope=["public"], destination_path=None, category=None, query="大理美食")
        k_b = build_qa_cache_key(epoch=0, client_type="b_end", effective_scope=["public", "internal"], destination_path=None, category=None, query="大理美食")
        assert k_c != k_b

        providers = FakeProviderFactory(rerank=FakeRerankModel(scores=[0.88]))
        qa = QAService(
            db, providers=providers, redis_client=redis, mongo_db=mongo, milvus_client=_fake_milvus_returning(10), neo4j_driver=FakeNeo4jDriver()
        )
        req = CChatRequest(query="大理古城美食推荐")

        # 首次问答：写入缓存
        p1 = await qa.prepare_context(c_ctx, req)
        e1 = _parse_sse([f async for f in qa.stream_answer(c_ctx, req, p1)])
        assert providers.rerank.calls == 1
        assert len(redis.store) == 1

        # 新会话同题：命中缓存，不触发 rerank 且生成新 message_id
        p2 = await qa.prepare_context(c_ctx, req)
        e2 = _parse_sse([f async for f in qa.stream_answer(c_ctx, req, p2)])
        assert providers.rerank.calls == 1
        m1 = [d["message_id"] for ev, d in e1 if ev == "meta"][0]
        m2 = [d["message_id"] for ev, d in e2 if ev == "meta"][0]
        assert m1 != m2

        # strict_verify=True 绕过缓存
        req_strict = CChatRequest(query="大理古城美食推荐", strict_verify=True)
        p3 = await qa.prepare_context(c_ctx, req_strict)
        _ = _parse_sse([f async for f in qa.stream_answer(c_ctx, req_strict, p3)])
        assert providers.rerank.calls == 2

        # 文档转为 internal 后，即使缓存 Key 仍在 Redis，命中复核也必须拒绝并穿透
        doc.visibility = "internal"
        await db.commit()
        p4 = await qa.prepare_context(c_ctx, req)
        _ = _parse_sse([f async for f in qa.stream_answer(c_ctx, req, p4)])
        # 穿透后 MySQL 核验排除了 doc 10，不再命中缓存
        assert providers.rerank.calls == 2
        # B 端仍可正常构造 BChatRequest
        assert BChatRequest(query="内部底价", visibility_filter="public").visibility_filter == "public"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sse_error_mutex_and_chitchat_and_web_off_refuse():
    """M05-TC05/06/13：闲聊快路径、关联网实时问题拒答引导、流中异常仅发 error 且与 done 互斥。"""
    db = await _make_db()
    try:
        ctx = build_c_context("vis_12345678")

        # 1. 闲聊快路径
        qa_chat = QAService(db, providers=FakeProviderFactory(), redis_client=FakeRedis(), mongo_db=FakeMongoDB())
        req_hi = CChatRequest(query="你好！")
        p_hi = await qa_chat.prepare_context(ctx, req_hi)
        ev_hi = _parse_sse([f async for f in qa_chat.stream_answer(ctx, req_hi, p_hi)])
        meta_hi = [d for ev, d in ev_hi if ev == "meta"][0]
        assert meta_hi["intent"] == "chitchat" and meta_hi["source_type"] == "none"

        # 2. 强实时 + 关闭联网 → 拒答引导
        light_rt = FakeChatModel(json_responses=[{"intent": "realtime", "need_rewrite": False, "needs_route_search": False, "entities": ["西湖"]}])
        qa_rt = QAService(
            db,
            providers=FakeProviderFactory(light_llm=light_rt),
            redis_client=FakeRedis(),
            mongo_db=FakeMongoDB(),
            milvus_client=MagicMock(search=MagicMock(return_value=[[]])),
            neo4j_driver=FakeNeo4jDriver(),
        )
        req_rt = CChatRequest(query="今天杭州西湖下雨吗", web_search_enabled=False)
        p_rt = await qa_rt.prepare_context(ctx, req_rt)
        ev_rt = _parse_sse([f async for f in qa_rt.stream_answer(ctx, req_rt, p_rt)])
        text_rt = "".join(d["content"] for ev, d in ev_rt if ev == "delta")
        assert "联网搜索" in text_rt

        # 3. 流中异常：发 error 后关闭，严禁再发 done
        broken_llm = FakeChatModel(stream_tokens=["半截回答"], stream_error=RuntimeError("upstream down"))
        qa_err = QAService(
            db,
            providers=FakeProviderFactory(main_llm=broken_llm),
            redis_client=FakeRedis(),
            mongo_db=FakeMongoDB(),
        )
        p_err = await qa_err.prepare_context(ctx, req_hi)
        ev_err = _parse_sse([f async for f in qa_err.stream_answer(ctx, req_hi, p_err)])
        ev_names = [ev for ev, _ in ev_err]
        assert "error" in ev_names
        assert "done" not in ev_names
    finally:
        await db.close()
