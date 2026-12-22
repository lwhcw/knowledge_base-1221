"""M04 严格双路入库（知识图谱完整性校验、回滚与重试）自动化测试套件。

所属模块：M04 文档入库流水线测试守门
核心职责：
    - 覆盖严格图谱抽取全部 12 项必测场景：全批成功、部分批次失败、全部批次失败、合法空图谱、
      JSON 单次修复成功/失败重试、Neo4j 连接失败/写入数量异常回滚、Milvus 已暂存回收、
      版本替换图谱失败旧版零影响、重试成功后无重复切片与关系、重试耗尽标记 failed。
    - 验证 `graph_writer.py` 的连接/超时/写入/数量校验/提交异常传播与事务一致性。
    - 验证 `kg_extractor.py` 的结构化日志（含 trace_id 且严禁泄露正文与密钥）与
      `TASK_DISPATCH_MODE=local_inprocess` 失败回滚行为。
"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.trace import set_trace_id
from app.ingestion import graph_writer, pipeline
from app.ingestion.chunker import DocChunk
from app.ingestion.converter import CorruptedFileError
from app.ingestion.kg_extractor import KGExtractionError, KGExtractionResult, KGExtractor
from app.ingestion.vector_writer import DocIndexMeta
from app.models.dictionary import DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.providers.base import UpstreamModelError
from app.tasks import ingest_tasks


def _async_db(db):
    """将同步 SQLite 会话包装为流水线所需的异步会话接口。"""
    return SimpleNamespace(
        **{
            name: AsyncMock(wraps=getattr(db, name))
            for name in ("get", "scalar", "scalars", "execute", "flush")
        }
    )


def _create_db(tmp_path, *, is_replace: bool):
    """构建真实 SQLite 事务环境（支持首次入库 v1 或版本替换 v1->v2）。"""
    engine = create_engine(f"sqlite:///{(tmp_path / 'strict_kg.db').as_posix()}")
    for model in (KbDocument, KbDocumentVersion, KbDocumentImage, DictDestination):
        model.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    with sessions.begin() as db:
        db.add(
            DictDestination(
                id=4,
                name="大理",
                level="city",
                path="/云南/大理",
                aliases=["大理市"],
                is_enabled=1,
            )
        )
        db.add(
            KbDocument(
                id=17,
                title="大理景区攻略",
                category="scenic",
                destination_id=4,
                destination_path="/云南/大理",
                valid_from=date(2026, 12, 21),
                current_version=1,
                parse_status="ready" if is_replace else "pending",
                minio_object_key="17/v1/old.md" if is_replace else "17/v1/doc.md",
                md_object_key="17/v1/content.md" if is_replace else None,
                file_ext="md",
                file_size=128,
                created_by=1,
                updated_by=1,
            )
        )
        if is_replace:
            db.add_all(
                [
                    KbDocumentVersion(
                        id=1,
                        doc_id=17,
                        version=1,
                        status="active",
                        file_name="old.md",
                        minio_object_key="17/v1/old.md",
                        file_hash="1" * 64,
                        chunk_count=2,
                        entity_count=2,
                        image_count=0,
                        created_by=1,
                    ),
                    KbDocumentVersion(
                        id=2,
                        doc_id=17,
                        version=2,
                        status="pending",
                        file_name="new.md",
                        minio_object_key="17/v2/new.md",
                        file_hash="2" * 64,
                        created_by=2,
                    ),
                ]
            )
        else:
            db.add(
                KbDocumentVersion(
                    id=1,
                    doc_id=17,
                    version=1,
                    status="pending",
                    file_name="doc.md",
                    minio_object_key="17/v1/doc.md",
                    file_hash="1" * 64,
                    created_by=1,
                )
            )

    class Sessions:
        """提供与生产代码一致的异步上下文会话入口。"""

        @asynccontextmanager
        async def __call__(self):
            with sessions() as db:
                yield _async_db(db)

        @asynccontextmanager
        async def begin(self):
            with sessions.begin() as db:
                yield _async_db(db)

    return Sessions(), sessions, engine


class _StatefulVectorStore:
    """带版本隔离与主键去重检查的内存 Milvus 写入替身。"""

    def __init__(self, initial_versions: dict[int, list[str]] | None = None) -> None:
        self.rows: dict[int, dict[str, bool]] = {}
        for ver, chunk_ids in (initial_versions or {}).items():
            self.rows[ver] = {cid: True for cid in chunk_ids}

    async def embed_and_insert(self, chunks: list[DocChunk], meta: DocIndexMeta, initial_enabled: bool) -> int:
        assert initial_enabled is False
        bucket = self.rows.setdefault(meta.version, {})
        for chunk in chunks:
            # 校验重试或幂等清理后不会产生同版本重复 chunk_id
            assert chunk.chunk_id not in bucket, f"检测到重复写入切片 {chunk.chunk_id}"
            bucket[chunk.chunk_id] = initial_enabled
        return len(chunks)

    async def set_version_enabled(self, doc_id: int, version: int, enabled: bool) -> int:
        bucket = self.rows.get(version, {})
        for cid in bucket:
            bucket[cid] = enabled
        return len(bucket)

    async def is_version_readable(self, doc_id: int, version: int, enabled: bool, count: int) -> bool:
        bucket = self.rows.get(version, {})
        return len(bucket) == count and all(state is enabled for state in bucket.values())

    async def delete_by_version(self, doc_id: int, version: int) -> None:
        self.rows.pop(version, None)


class _StatefulGraphStore:
    """带版本隔离与关系去重检查的内存 Neo4j 写入替身。"""

    def __init__(self, initial_edges: dict[int, list[tuple[str, str, str]]] | None = None) -> None:
        self.edges: dict[int, dict[tuple[str, str, str], bool]] = {}
        for ver, rels in (initial_edges or {}).items():
            self.edges[ver] = {rel: True for rel in rels}
        self.upsert_calls = 0

    async def upsert_kg(self, kg: KGExtractionResult, meta: DocIndexMeta, initial_enabled: bool) -> int:
        assert initial_enabled is False
        self.upsert_calls += 1
        bucket = self.edges.setdefault(meta.version, {})
        for rel_key in kg.relations:
            assert rel_key not in bucket, f"检测到重复写入关系 {rel_key}"
            bucket[rel_key] = initial_enabled
        return len(kg.relations)

    async def set_version_enabled(self, doc_id: int, version: int, enabled: bool) -> int:
        bucket = self.edges.get(version, {})
        for rel_key in bucket:
            bucket[rel_key] = enabled
        return len(bucket)

    async def delete_by_version(self, doc_id: int, version: int) -> None:
        self.edges.pop(version, None)


def _two_batch_markdown() -> str:
    """构造会拆分为 2 个不同章节批次的测试 Markdown 文本。"""
    return (
        "# 大理古城\n"
        "苍山位于大理市，大理乳扇是当地特色食物。\n\n"
        "# 洱海景区\n"
        "洱海位于大理市，双廊古镇邻近洱海。\n"
    )


def _valid_batch_1() -> dict:
    return {
        "entities": [
            {"name": "大理市", "type": "Destination"},
            {"name": "苍山", "type": "ScenicSpot"},
            {"name": "大理乳扇", "type": "Food"},
        ],
        "relations": [
            {
                "source": "苍山",
                "source_type": "ScenicSpot",
                "target": "大理市",
                "target_type": "Destination",
                "relation": "LOCATED_IN",
                "desc": "苍山位于大理市",
            },
            {
                "source": "大理市",
                "source_type": "Destination",
                "target": "大理乳扇",
                "target_type": "Food",
                "relation": "RECOMMENDS",
                "desc": "大理乳扇是当地特色食物",
            },
        ],
    }


def _valid_batch_2() -> dict:
    return {
        "entities": [
            {"name": "大理市", "type": "Destination"},
            {"name": "洱海", "type": "ScenicSpot"},
            {"name": "双廊古镇", "type": "ScenicSpot"},
        ],
        "relations": [
            {
                "source": "洱海",
                "source_type": "ScenicSpot",
                "target": "大理市",
                "target_type": "Destination",
                "relation": "LOCATED_IN",
                "desc": "洱海位于大理市",
            },
            {
                "source": "双廊古镇",
                "source_type": "ScenicSpot",
                "target": "洱海",
                "target_type": "ScenicSpot",
                "relation": "NEAR_BY",
                "desc": "双廊古镇邻近洱海",
            },
        ],
    }


def _wire_pipeline(monkeypatch, factory, vector, graph, extractor, markdown: str):
    """装配 IngestPipeline 及其锁、MinIO、图片与缓存 epoch 依赖。"""
    monkeypatch.setattr(pipeline, "get_session_factory", lambda: factory)
    lock = AsyncMock(owned=AsyncMock(return_value=True))

    @asynccontextmanager
    async def document_lock(_doc_id: int):
        yield lock

    monkeypatch.setattr(pipeline, "_document_lock", document_lock)
    monkeypatch.setattr(pipeline, "read_object_bytes", AsyncMock(return_value=markdown.encode()))
    monkeypatch.setattr(pipeline, "put_object_bytes", AsyncMock())

    ingest = pipeline.IngestPipeline(vector, graph, extractor)
    monkeypatch.setattr(ingest.images, "discard_staged", AsyncMock())
    monkeypatch.setattr(ingest.images, "process_markdown", AsyncMock(return_value=(markdown, 0)))
    monkeypatch.setattr(ingest, "_bump_epoch", AsyncMock())
    return ingest


# ==============================================================================
# 场景 1~6：KGExtractor 与完整流水线严格批次校验
# ==============================================================================


@pytest.mark.asyncio
async def test_01_all_kg_batches_succeed_ingests_ready(tmp_path, monkeypatch):
    """场景 1：图谱全部批次抽取成功，正常入库并提交 ready。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = [_valid_batch_1(), _valid_batch_2()]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        summary = await ingest.run(17, 1, False, last_attempt=True, enqueue_cleanup=AsyncMock())
        assert summary.status == "ready"
        assert summary.chunk_count == 2
        assert summary.entity_count == 5
        assert len(graph.edges[1]) == 4
        assert all(graph.edges[1].values())
        assert all(vector.rows[1].values())
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            ver = db.get(KbDocumentVersion, 1)
            assert doc.parse_status == "ready" and ver.status == "active"
            assert ver.entity_count == 5
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_02_partial_kg_batch_failure_forbids_ready_and_cleans_milvus(tmp_path, monkeypatch):
    """场景 2 & 9：图谱部分批次抽取失败，严禁提交 ready，且回收已暂存的 Milvus 数据。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        # 第 1 批成功，第 2 批上游模型失败
        model.ainvoke_json.side_effect = [_valid_batch_1(), UpstreamModelError()]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        with pytest.raises(UpstreamModelError):
            await ingest.run(17, 1, False, last_attempt=False, enqueue_cleanup=AsyncMock())

        # 图谱抽取未全部完成时绝不调用 Neo4j 写入，且已暂存的 Milvus 切片被回收
        assert graph.upsert_calls == 0
        assert 1 not in vector.rows
        assert 1 not in graph.edges
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            ver = db.get(KbDocumentVersion, 1)
            assert doc.parse_status == "processing"
            assert ver.status == "processing"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_03_all_kg_batches_fail_forbids_ready(tmp_path, monkeypatch):
    """场景 3：图谱全部批次抽取失败（如模型超时），禁止提交 ready 并回收暂存资产。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = TimeoutError("LLM timeout")
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        with pytest.raises(TimeoutError):
            await ingest.run(17, 1, False, last_attempt=False, enqueue_cleanup=AsyncMock())

        assert graph.upsert_calls == 0
        assert 1 not in vector.rows
        with sessions() as db:
            assert db.get(KbDocument, 17).parse_status != "ready"
            assert db.get(KbDocumentVersion, 1).status != "active"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_04_valid_empty_kg_response_ingests_ready(tmp_path, monkeypatch):
    """场景 4：模型正常返回合法空实体与空关系数组，区分于异常空图谱，允许正常入库。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = [
            {"entities": [], "relations": []},
            {"entities": [], "relations": []},
        ]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        summary = await ingest.run(17, 1, False, last_attempt=True, enqueue_cleanup=AsyncMock())
        assert summary.status == "ready"
        assert summary.entity_count == 0
        assert graph.upsert_calls == 1
        assert graph.edges[1] == {}
        with sessions() as db:
            assert db.get(KbDocument, 17).parse_status == "ready"
            assert db.get(KbDocumentVersion, 1).status == "active"
            assert db.get(KbDocumentVersion, 1).entity_count == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_05_json_format_repair_succeeds_and_ingests_ready(tmp_path, monkeypatch):
    """场景 5：模型返回结构错误后经一次格式修复成功，正常入库。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        # 第 1 批首次返回缺 relations 字段的错误结构，单次修复后返回合法结构；第 2 批一次成功
        model.ainvoke_json.side_effect = [
            {"entities": "invalid-type"},
            _valid_batch_1(),
            _valid_batch_2(),
        ]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        summary = await ingest.run(17, 1, False, last_attempt=True, enqueue_cleanup=AsyncMock())
        assert summary.status == "ready"
        assert model.ainvoke_json.await_count == 3
        assert len(graph.edges[1]) == 4
        with sessions() as db:
            assert db.get(KbDocument, 17).parse_status == "ready"
            assert db.get(KbDocumentVersion, 1).status == "active"
    finally:
        engine.dispose()


def test_06_json_format_repair_fails_raises_retryable_and_triggers_celery_retry(monkeypatch):
    """场景 6：JSON 格式修复后仍失败，抛出可重试 KGExtractionError 并进入 Celery 重试。"""
    import asyncio

    model = AsyncMock()
    # 首次结构错 + 修复仍结构错 -> 仅调用 2 次即终止，不做多层循环重试
    model.ainvoke_json.side_effect = [
        {"entities": [{"name": "", "type": "ScenicSpot"}], "relations": []},
        {"entities": "still-broken"},
    ]
    chunks = [DocChunk("17_v1_0001", "大理", "苍山位于大理市。", [])]

    with pytest.raises(KGExtractionError) as exc_info:
        asyncio.run(KGExtractor(model).extract_and_normalize(chunks, "/云南/大理", []))

    assert model.ainvoke_json.await_count == 2
    assert exc_info.value.batch_index == 1
    assert exc_info.value.total_batches == 1
    assert exc_info.value.succeeded_batches == 0
    assert exc_info.value.error_type == "ValidationError"

    # 验证 Celery 对 KGExtractionError 执行重试，而对 CorruptedFileError 不重试
    run_mock = AsyncMock(side_effect=[exc_info.value, {"status": "ready"}])
    monkeypatch.setattr(ingest_tasks, "_run", run_mock)
    result = ingest_tasks.ingest_document_task.apply(
        args=(17, 1, False, "tr_repair_retry"), throw=False
    ).get()
    assert result == {"status": "ready"}
    assert run_mock.await_count == 2

    terminal_mock = AsyncMock(side_effect=CorruptedFileError("坏文件"))
    monkeypatch.setattr(ingest_tasks, "_run", terminal_mock)
    failed_res = ingest_tasks.ingest_document_task.apply(
        args=(17, 1, False, "tr_terminal"), throw=False
    )
    assert isinstance(failed_res.result, CorruptedFileError)
    assert terminal_mock.await_count == 1


# ==============================================================================
# 场景 7~8：Neo4j 连接失败、写入超时、数量异常与事务提交异常
# ==============================================================================


def test_07_neo4j_connection_failure_triggers_celery_retry(monkeypatch):
    """场景 7：Neo4j 连接失败向上传播并触发 Celery 重试。"""
    import asyncio

    neo = MagicMock()
    neo.session.return_value.__aenter__.side_effect = ConnectionError("Neo4j unreachable")
    monkeypatch.setattr(graph_writer, "get_neo4j_driver", lambda: neo)

    kg = KGExtractionResult(total_batches=1, succeeded_batches=1)
    meta = DocIndexMeta(17, 1, "public", "scenic", "/云南/大理", 0, 9999999999, "大理")
    with pytest.raises(ConnectionError):
        asyncio.run(graph_writer.GraphWriter().upsert_kg(kg, meta, False))

    # 确认在 Celery 任务层触发重试直至成功
    run_mock = AsyncMock(side_effect=[ConnectionError("Neo4j unreachable"), {"status": "ready"}])
    monkeypatch.setattr(ingest_tasks, "_run", run_mock)
    res = ingest_tasks.ingest_document_task.apply(
        args=(17, 1, False, "tr_neo4j_conn"), throw=False
    ).get()
    assert res == {"status": "ready"}
    assert run_mock.await_count == 2


@pytest.mark.asyncio
async def test_08_neo4j_written_count_mismatch_triggers_rollback(tmp_path, monkeypatch):
    """场景 8：Neo4j 实际写入关系数与预期不匹配时触发回滚，回收 Milvus 与 Neo4j 暂存。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = [_valid_batch_1(), _valid_batch_2()]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()

        # 注入 Neo4j 写入数量异常（预期 4 条关系，仅返回 2 条）
        async def bad_upsert(kg, meta, initial_enabled):
            graph.edges[meta.version] = {next(iter(kg.relations)): False}
            return 2

        graph.upsert_kg = AsyncMock(side_effect=bad_upsert)
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        with pytest.raises(RuntimeError, match="Neo4j 写入关系数量不匹配"):
            await ingest.run(17, 1, False, last_attempt=False, enqueue_cleanup=AsyncMock())

        # 回滚后 Milvus 与 Neo4j 暂存全部清空，文档未提交 ready
        assert 1 not in vector.rows
        assert 1 not in graph.edges
        with sessions() as db:
            assert db.get(KbDocument, 17).parse_status == "processing"
            assert db.get(KbDocumentVersion, 1).status == "processing"
    finally:
        engine.dispose()


@pytest.mark.parametrize("failure_mode", ["timeout", "entity_error", "mismatch", "commit_error"])
@pytest.mark.asyncio
async def test_graph_writer_error_propagation_and_tx_consistency(monkeypatch, failure_mode):
    """核对 GraphWriter 在超时、写入异常、数量不匹配、提交异常时均不吞没异常。"""
    neo = MagicMock()
    session = neo.session.return_value.__aenter__.return_value
    tx = MagicMock()
    session.begin_transaction = AsyncMock()
    session.begin_transaction.return_value.__aenter__.return_value = tx
    tx.commit = AsyncMock()

    entity_res = MagicMock(consume=AsyncMock())
    rel_res = MagicMock(single=AsyncMock(return_value={"written": 1}))

    if failure_mode == "timeout":
        tx.run = AsyncMock(side_effect=TimeoutError("Neo4j write timeout"))
    elif failure_mode == "entity_error":
        tx.run = AsyncMock(side_effect=RuntimeError("Cypher entity error"))
    elif failure_mode == "mismatch":
        rel_res.single = AsyncMock(return_value={"written": 0})
        tx.run = AsyncMock(side_effect=[entity_res, entity_res, rel_res])
    elif failure_mode == "commit_error":
        tx.run = AsyncMock(side_effect=[entity_res, entity_res, rel_res])
        tx.commit = AsyncMock(side_effect=ConnectionError("Tx commit failed"))

    monkeypatch.setattr(graph_writer, "get_neo4j_driver", lambda: neo)

    kg = KGExtractionResult(
        entities={
            "scenicspot:苍山:大理": {
                "uid": "scenicspot:苍山:大理",
                "name": "苍山",
                "label": "ScenicSpot",
                "destination_path": "/云南/大理",
                "destination_city": "大理",
            },
            "destination:大理:大理": {
                "uid": "destination:大理:大理",
                "name": "大理",
                "label": "Destination",
                "destination_path": "/云南/大理",
                "destination_city": "大理",
            },
        },
        relations={("scenicspot:苍山:大理", "destination:大理:大理", "LOCATED_IN"): "位于"},
        total_batches=1,
        succeeded_batches=1,
    )
    meta = DocIndexMeta(17, 1, "public", "scenic", "/云南/大理", 0, 9999999999, "大理")

    with pytest.raises((TimeoutError, RuntimeError, ConnectionError)):
        await graph_writer.GraphWriter().upsert_kg(kg, meta, False)

    if failure_mode != "commit_error":
        tx.commit.assert_not_awaited()


# ==============================================================================
# 场景 10~12：版本替换旧版保护、重试无重复数据、重试耗尽标记 failed
# ==============================================================================


@pytest.mark.asyncio
async def test_10_replace_version_kg_failure_keeps_old_version_serving(tmp_path, monkeypatch):
    """场景 10：版本替换期间图谱失败，仅标记 v2 失败，v1 保持 active 与在线服务。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=True)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = [_valid_batch_1(), UpstreamModelError()]
        vector = _StatefulVectorStore(initial_versions={1: ["17_v1_0001", "17_v1_0002"]})
        graph = _StatefulGraphStore(
            initial_edges={1: [("scenicspot:苍山:大理", "destination:大理:大理", "LOCATED_IN")]}
        )
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        with pytest.raises(UpstreamModelError):
            await ingest.run(17, 2, True, last_attempt=True, enqueue_cleanup=AsyncMock())

        # v2 暂存全部清理，v1 切片与图谱保持启用
        assert 2 not in vector.rows and 2 not in graph.edges
        assert vector.rows[1] == {"17_v1_0001": True, "17_v1_0002": True}
        assert all(graph.edges[1].values())
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            v1 = db.get(KbDocumentVersion, 1)
            v2 = db.get(KbDocumentVersion, 2)
            assert doc.current_version == 1 and doc.parse_status == "ready"
            assert doc.minio_object_key == "17/v1/old.md"
            assert v1.status == "active"
            assert v2.status == "failed" and v2.error_msg is not None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_11_retry_success_has_no_duplicate_chunks_or_relations(tmp_path, monkeypatch):
    """场景 11：首次图谱失败后重试成功，Milvus 切片与 Neo4j 关系均无重复。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        # 第 1 次执行：第 2 批失败；第 2 次重试：全部成功
        model.ainvoke_json.side_effect = [
            _valid_batch_1(),
            UpstreamModelError(),
            _valid_batch_1(),
            _valid_batch_2(),
        ]
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        with pytest.raises(UpstreamModelError):
            await ingest.run(17, 1, False, last_attempt=False, enqueue_cleanup=AsyncMock())
        assert 1 not in vector.rows and 1 not in graph.edges

        summary = await ingest.run(17, 1, False, last_attempt=False, enqueue_cleanup=AsyncMock())
        assert summary.status == "ready"
        assert sorted(vector.rows[1]) == ["17_v1_0001", "17_v1_0002"]
        assert len(graph.edges[1]) == 4
        with sessions() as db:
            assert db.get(KbDocument, 17).parse_status == "ready"
            assert db.get(KbDocumentVersion, 1).status == "active"
    finally:
        engine.dispose()


def test_12_exhausted_retries_marks_document_and_version_failed(tmp_path, monkeypatch):
    """场景 12：Celery 3 次重试全部耗尽后，正确标记首次入库文档与版本为 failed。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = UpstreamModelError()
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )

        async def fake_run(doc_id, version, is_replace, last_attempt, trace_id):
            await ingest.run(
                doc_id, version, is_replace, last_attempt=last_attempt, enqueue_cleanup=AsyncMock()
            )
            return {"status": "ready"}

        monkeypatch.setattr(ingest_tasks, "_run", fake_run)

        result = ingest_tasks.ingest_document_task.apply(
            args=(17, 1, False, "tr_exhausted"), throw=False
        )
        assert isinstance(result.result, RuntimeError)
        # 首次执行 + 3 次重试 = 共执行 4 次
        assert model.ainvoke_json.await_count == 4
        assert 1 not in vector.rows and 1 not in graph.edges
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            ver = db.get(KbDocumentVersion, 1)
            assert doc.parse_status == "failed" and doc.error_msg is not None
            assert ver.status == "failed" and ver.error_msg is not None
    finally:
        engine.dispose()


# ==============================================================================
# 补充守门：日志脱敏/trace_id 与 local_inprocess 模式
# ==============================================================================


@pytest.mark.asyncio
async def test_kg_extractor_logs_structured_fields_without_body_or_secrets():
    """验证图谱日志包含批次统计与 trace_id，且严禁输出文档正文或模型密钥。"""
    records: list[dict] = []
    sink_id = logger.add(lambda msg: records.append(msg.record))
    try:
        set_trace_id("tr_kg_log_check")
        secret_body = "SECRET_DOC_BODY_DO_NOT_LOG_sk-live-999999"
        model = AsyncMock()
        model.ainvoke_json.side_effect = [
            _valid_batch_1(),
            RuntimeError("upstream error with sk-live-999999"),
        ]
        chunks = [
            DocChunk("17_v1_0001", "章节一", f"苍山位于大理市。{secret_body}", []),
            DocChunk("17_v1_0002", "章节二", f"洱海位于大理市。{secret_body}", []),
        ]

        with pytest.raises(RuntimeError):
            await KGExtractor(model).extract_and_normalize(chunks, "/云南/大理", [])

        assert records
        error_record = records[-1]
        extra = error_record["extra"]
        assert extra["total_batches"] == 2
        assert extra["succeeded_batches"] == 1
        assert extra["failed_batch_index"] == 2
        assert extra["error_type"] == "RuntimeError"
        assert extra["trace_id"] == "tr_kg_log_check"
        serialized = f"{error_record['message']} {extra}"
        assert "SECRET_DOC_BODY" not in serialized
        assert "sk-live-999999" not in serialized
    finally:
        logger.remove(sink_id)


@pytest.mark.asyncio
async def test_local_inprocess_kg_failure_rolls_back_and_marks_failed(tmp_path, monkeypatch):
    """验证 TASK_DISPATCH_MODE=local_inprocess 模式下，图谱失败会回收暂存并标记 failed。"""
    factory, sessions, engine = _create_db(tmp_path, is_replace=False)
    try:
        model = AsyncMock()
        model.ainvoke_json.side_effect = UpstreamModelError()
        vector = _StatefulVectorStore()
        graph = _StatefulGraphStore()
        ingest = _wire_pipeline(
            monkeypatch, factory, vector, graph, KGExtractor(model), _two_batch_markdown()
        )
        monkeypatch.setattr(
            ingest_tasks,
            "get_provider_factory",
            lambda: SimpleNamespace(
                get_embedding_model=lambda: AsyncMock(),
                get_chat_model=lambda _tier: model,
            ),
        )
        monkeypatch.setattr(ingest_tasks, "IngestPipeline", lambda *_args, **_kwargs: ingest)

        await ingest_tasks._run_local_ingest(17, 1, False, "tr_local_kg_fail")

        assert 1 not in vector.rows and 1 not in graph.edges
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            ver = db.get(KbDocumentVersion, 1)
            assert doc.parse_status == "failed"
            assert ver.status == "failed"
    finally:
        engine.dispose()
