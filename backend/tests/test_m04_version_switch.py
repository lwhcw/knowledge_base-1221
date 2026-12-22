"""M04 切版验收，使用真实 SQLite 事务和可注入故障的外部存储替身。"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.ingestion import cleanup, pipeline
from app.ingestion.kg_extractor import KGExtractionResult
from app.models.dictionary import DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.tasks import ingest_tasks


def _async_db(db):
    """给生产代码提供异步会话方法，读写仍由同一测试数据库事务执行。"""
    return SimpleNamespace(
        **{
            name: AsyncMock(wraps=getattr(db, name))
            for name in ("get", "scalar", "scalars", "execute", "flush")
        }
    )


@pytest.fixture
def version_db(tmp_path):
    """建立 v1 在线、v2 待处理的真实事务记录，并在提交两侧提供一次性断点。"""
    engine = create_engine(f"sqlite:///{(tmp_path / 'versions.db').as_posix()}")
    for model in (KbDocument, KbDocumentVersion, KbDocumentImage, DictDestination):
        model.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(
            KbDocument(
                id=17,
                title="票价",
                category="scenic",
                destination_id=4,
                destination_path="/云南/大理",
                valid_from=date(2026, 12, 21),
                current_version=1,
                parse_status="ready",
                minio_object_key="17/v1/old.md",
                md_object_key="17/v1/content.md",
                file_ext="md",
                file_size=8,
                created_by=1,
                updated_by=1,
            )
        )
        db.add_all(
            [
                KbDocumentVersion(
                    id=version,
                    doc_id=17,
                    version=version,
                    status=status,
                    file_name=f"{name}.md",
                    minio_object_key=f"17/v{version}/{name}.md",
                    file_hash=str(version) * 64,
                    created_by=2,
                )
                for version, name, status in [(1, "old", "active"), (2, "new", "pending")]
            ]
        )
        db.add_all(
            [
                KbDocumentImage(
                    id=version,
                    doc_id=17,
                    version=version,
                    image_key=f"img_version_{version}",
                    minio_object_key=f"17/v{version}/image.png",
                    mime_type="image/png",
                    visibility="public",
                    is_deleted=int(version == 2),
                )
                for version in (1, 2)
            ]
        )

    class Sessions:
        """复用 SQLAlchemy 会话，允许在持久化提交前后注入模拟连接故障。"""

        fault = None
        check_before_commit = None

        @asynccontextmanager
        async def __call__(self):
            """模拟 Worker 普通读取会话。"""
            with sessions() as db:
                yield _async_db(db)

        @asynccontextmanager
        async def begin(self):
            """提交事务，并在首次切至 v2 时触发选定故障点。"""
            fault = None
            with sessions.begin() as db:
                yield _async_db(db)
                document = next(
                    (row for row in db.identity_map.values() if isinstance(row, KbDocument)), None
                )
                if document and document.current_version == 2 and self.fault:
                    fault, self.fault = self.fault, None
                    self.check_before_commit()
                    if fault == "before":
                        raise ConnectionError("提交前断开")
            if fault == "after":
                raise ConnectionError("提交成功但响应丢失")

    yield Sessions(), sessions
    engine.dispose()


@pytest.mark.parametrize("fault", ["before", "after", "dispatch"])
async def test_version_switch_replays_correct_side_of_commit(version_db, monkeypatch, fault):
    """三种断点均检查真实提交边界、唯一可召回版本、回滚对象及收尾重放。"""
    factory, sessions = version_db
    monkeypatch.setattr(pipeline, "get_session_factory", lambda: factory)
    monkeypatch.setattr(cleanup, "get_session_factory", lambda: factory)
    lock = AsyncMock(owned=AsyncMock(return_value=True))

    @asynccontextmanager
    async def document_lock(doc_id):
        """保持测试文档拥有锁，事务故障由数据库夹具控制。"""
        assert doc_id == 17
        yield lock

    def visible_versions():
        """按 M05 的当前版本核验模拟 MySQL 对索引双版本候选的裁决。"""
        with sessions() as db:
            doc = db.get(KbDocument, 17)
            return {
                version
                for version, enabled in vector_index.items()
                if enabled and doc.parse_status == "ready" and doc.current_version == version
            }

    async def stage_vector(chunks, meta, initial_enabled):
        """记录新版切片预写状态，确认旧版在暂存阶段仍可用。"""
        assert initial_enabled is False and visible_versions() == {1}
        vector_index[meta.version] = initial_enabled
        return len(chunks)

    async def stage_graph(_, meta, initial_enabled):
        """记录目标关系预写状态并返回实写数量。"""
        assert initial_enabled is False
        graph_index[meta.version] = initial_enabled
        return 1

    def index_writer(index):
        """提供版本隔离的索引替身，并以真实内容记录删除和启停结果。"""

        async def set_enabled(doc_id, version, enabled):
            """更新指定版本，并允许已清理的归档版本重复接收禁用请求。"""
            assert doc_id == 17
            if version not in index:
                return 0
            index[version] = enabled
            return 1

        async def delete_version(doc_id, version):
            """只回收指定版本，重复删除为空操作。"""
            assert doc_id == 17
            index.pop(version, None)

        return SimpleNamespace(
            set_version_enabled=AsyncMock(side_effect=set_enabled),
            delete_by_version=AsyncMock(side_effect=delete_version),
        )

    def before_commit():
        """另一个会话观察到 v1 仍生效，即便 v2 的两路索引已经启用。"""
        assert vector_index == graph_index == {1: True, 2: True}
        assert visible_versions() == {1}

    factory.fault = fault if fault in {"before", "after"} else None
    factory.check_before_commit = before_commit
    monkeypatch.setattr(pipeline, "_document_lock", document_lock)
    vector_index, graph_index = {1: True}, {1: True}
    vector, graph = index_writer(vector_index), index_writer(graph_index)
    vector.embed_and_insert = AsyncMock(side_effect=stage_vector)
    vector.is_version_readable = AsyncMock(return_value=True)
    graph.upsert_kg = AsyncMock(side_effect=stage_graph)
    kg = KGExtractionResult(relations={("s", "t", "NEAR_BY"): "靠近"})
    ingest = pipeline.IngestPipeline(
        vector,
        graph,
        AsyncMock(
            extract_and_normalize=AsyncMock(return_value=kg),
        ),
    )
    monkeypatch.setattr(ingest.images, "discard_staged", AsyncMock())
    monkeypatch.setattr(
        ingest.images, "process_markdown", AsyncMock(return_value=("# 门票\n票价 100 元", 1))
    )
    monkeypatch.setattr(
        pipeline, "read_object_bytes", AsyncMock(return_value=b"# Ticket\n100 yuan")
    )
    monkeypatch.setattr(pipeline, "put_object_bytes", AsyncMock())
    epoch = AsyncMock()
    monkeypatch.setattr(ingest, "_bump_epoch", epoch)
    enqueue = AsyncMock(
        side_effect=[ConnectionError("派发失败"), None] if fault == "dispatch" else None
    )

    with pytest.raises(ConnectionError):
        await ingest.run(17, 2, True, last_attempt=fault == "after", enqueue_cleanup=enqueue)

    with sessions() as db:
        version_statuses = list(
            db.scalars(select(KbDocumentVersion.status).order_by(KbDocumentVersion.version))
        )
        if fault == "before":
            assert visible_versions() == {1} and version_statuses == ["active", "processing"]
            assert vector_index == graph_index == {1: True}
            assert db.get(KbDocumentImage, 2).is_deleted == 1
        else:
            assert visible_versions() == {2} and version_statuses == ["archived", "active"]
            assert db.get(KbDocumentImage, 2).is_deleted == 0
            assert db.get(KbDocument, 17).minio_object_key == "17/v2/new.md"
    assert epoch.await_count == enqueue.await_count == int(fault == "dispatch")

    assert (
        await ingest.run(17, 2, True, last_attempt=True, enqueue_cleanup=enqueue)
    ).status == "ready"
    assert visible_versions() == {2}
    assert vector_index == graph_index == {1: False, 2: True}
    assert (
        vector.embed_and_insert.await_count
        == graph.upsert_kg.await_count
        == 1 + int(fault == "before")
    )
    assert epoch.await_count == enqueue.await_count == 1 + int(fault == "dispatch")
    enqueue.assert_awaited_with(17, 1)

    monkeypatch.setattr(cleanup, "VectorWriter", vector)
    monkeypatch.setattr(cleanup, "GraphWriter", lambda: graph)
    remove = AsyncMock(side_effect=[ConnectionError("图片删除中断"), None])
    monkeypatch.setattr(cleanup, "remove_object", remove)
    assert await cleanup.cleanup_old_version(17, 2) is False
    with pytest.raises(ConnectionError):
        await cleanup.cleanup_old_version(17, 1)
    assert await cleanup.cleanup_old_version(17, 1)
    assert await cleanup.cleanup_old_version(17, 1)
    assert vector_index == graph_index == {2: True}
    assert remove.await_count == 2
    assert all(call.args[1] == "17/v1/image.png" for call in remove.await_args_list)
    with sessions() as db:
        assert db.get(KbDocumentImage, 1).is_deleted == 1
        assert db.get(KbDocumentImage, 2).is_deleted == 0
        assert db.get(KbDocumentVersion, 1).minio_object_key == "17/v1/old.md"


async def test_exhausted_replacement_does_not_mark_current_document_failed(version_db, monkeypatch):
    """替换重试耗尽时只标记 v2 失败，保留 v1 在线与当前文件字段。"""
    factory, sessions = version_db
    monkeypatch.setattr(pipeline, "get_session_factory", lambda: factory)
    ingest = pipeline.IngestPipeline(AsyncMock(), AsyncMock(), AsyncMock())
    monkeypatch.setattr(ingest.images, "discard_staged", AsyncMock())
    with sessions.begin() as db:
        db.get(KbDocumentVersion, 2).status = "processing"
    await ingest._rollback_staging(17, 2, ConnectionError(), terminal=True)
    with sessions() as db:
        assert db.get(KbDocumentVersion, 2).status == "failed"
        assert db.get(KbDocumentVersion, 1).status == "active"
        doc = db.get(KbDocument, 17)
        assert (doc.parse_status, doc.error_msg, doc.current_version) == ("ready", None, 1)
        assert doc.minio_object_key == "17/v1/old.md"


async def test_replace_version_parser_failure_keeps_v1_active(
    version_db, monkeypatch
):
    """版本替换时若本地 MinerU 解析最终失败，仅标记 v2 失败且 v1 继续在线服务。"""
    from app.core.config import get_settings
    from app.ingestion import converter

    factory, sessions = version_db
    with sessions.begin() as db:
        doc = db.get(KbDocument, 17)
        doc.visibility = "internal"
        v2 = db.get(KbDocumentVersion, 2)
        v2.file_name = "secret_v2.pdf"
        v2.minio_object_key = "17/v2/secret_v2.pdf"

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("MINERU_MODE", "local")
    monkeypatch.setenv("MINERU_LOCAL_BASE_URL", "http://mineru:8000")
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(pipeline, "get_session_factory", lambda: factory)
        lock = AsyncMock(owned=AsyncMock(return_value=True))

        @asynccontextmanager
        async def document_lock(_doc_id):
            yield lock

        monkeypatch.setattr(pipeline, "_document_lock", document_lock)
        monkeypatch.setattr(
            pipeline, "read_object_bytes", AsyncMock(return_value=b"%PDF-1.7\n%internal-v2")
        )
        monkeypatch.setattr(
            converter.LocalMinerUAdapter,
            "convert",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("本地 MinerU 服务不可用")),
        )
        vector = AsyncMock()
        graph = AsyncMock()
        ingest = pipeline.IngestPipeline(vector, graph, AsyncMock())
        monkeypatch.setattr(ingest.images, "discard_staged", AsyncMock())

        with pytest.raises(RuntimeError, match="本地 MinerU 服务不可用"):
            await ingest.run(17, 2, True, last_attempt=True, enqueue_cleanup=AsyncMock())

        with sessions() as db:
            doc = db.get(KbDocument, 17)
            assert doc.current_version == 1 and doc.parse_status == "ready"
            assert doc.minio_object_key == "17/v1/old.md"
            assert db.get(KbDocumentVersion, 1).status == "active"
            assert db.get(KbDocumentVersion, 2).status == "failed"
    finally:
        get_settings.cache_clear()


def test_celery_retries_ingest_and_cleanup_independently(monkeypatch):
    """通过 Celery 本地执行确认收尾异常会发起重试，旧版清理使用独立队列。"""
    run = AsyncMock(side_effect=[ConnectionError(), {"status": "ready"}])
    clean = AsyncMock(side_effect=[ConnectionError(), True])
    monkeypatch.setattr(ingest_tasks, "_run", run)
    monkeypatch.setattr(ingest_tasks, "cleanup_old_version", clean)
    monkeypatch.setattr(ingest_tasks, "close_neo4j", AsyncMock())
    monkeypatch.setattr(ingest_tasks, "close_mysql", AsyncMock())

    ingest_task = ingest_tasks.ingest_document_task
    cleanup_task = ingest_tasks.cleanup_old_version_task
    assert ingest_task.apply(args=(17, 2, True, "test-trace"), throw=False).get() == {
        "status": "ready"
    }
    assert cleanup_task.apply(args=(17, 1, "test-trace"), throw=False).get() == {
        "status": "cleaned"
    }
    assert [call.args for call in run.await_args_list] == [(17, 2, True, False, "test-trace")] * 2
    assert [call.args for call in clean.await_args_list] == [(17, 1)] * 2
    routes = ingest_tasks.celery_app.conf.task_routes
    assert routes[ingest_task.name]["queue"] == "ingest_queue"
    assert routes[cleanup_task.name]["queue"] == "maintenance_queue"
