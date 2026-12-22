"""M03/M04 维护回归，使用独立替身验证管理权限、五库核验、原版本重建与定向清理。"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.core.exceptions import BusinessError
from app.core.security import create_access_token
from app.ingestion import maintenance, vector_writer
from app.models.document import KbDocument, KbDocumentVersion
from app.schemas.maintenance import Item, MaintenanceRequest, Report, Target
from app.services import document_service
from app.services import maintenance_service as service
from app.tasks import maintenance_tasks as tasks

URL = "/api/v1/b/maintenance/"
TARGET = {"doc_id": 8, "version": 2}


def _auth(db, role):
    """签发模拟登录身份，角色由测试 MySQL 实时返回。"""
    db.get.return_value = SimpleNamespace(id=5, username="operator", status=1, role=role)
    token, *_ = create_access_token(5, "operator", role)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("operation", ["inspect", "rebuild", "cleanup"])
@pytest.mark.parametrize("role", ["staff", "editor"])
def test_only_admin(phase1_api, operation, role):
    """禁止非管理员发起任务或读取报告，即使知道正确确认文字。"""
    client, db, _ = phase1_api
    headers = _auth(db, role)
    body = {} if operation == "inspect" else {"targets": [TARGET], "confirmation": "确认清理"}
    assert client.post(URL + operation, json=body, headers=headers).json()["code"] == 40302
    assert client.get(URL + operation, headers=headers).json()["code"] == 40302


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"confirmation": "确认清理"},
        {"targets": [TARGET]},
        {"targets": [TARGET], "confirmation": "删除"},
        {"targets": [TARGET, TARGET], "confirmation": "确认清理"},
        {"targets": [TARGET], "confirmation": "确认清理", "all": True},
    ],
)
def test_cleanup_requires_explicit_scope(phase1_api, body):
    """清理必须显式选择唯一版本并匹配确认文字。"""
    client, db, _ = phase1_api
    response = client.post(URL + "cleanup", json=body, headers=_auth(db, "admin"))
    assert response.json()["code"] == 40001


@pytest.fixture
def storage(monkeypatch):
    """隔离五库和锁，构造 MySQL 已提交的单切片版本。"""
    db = AsyncMock()
    db.add = Mock()
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    factory.begin.return_value.__aenter__.return_value = db
    for module in (maintenance, service):
        monkeypatch.setattr(module, "get_session_factory", lambda: factory)
    doc = KbDocument(
        id=8,
        title="三塔",
        current_version=2,
        visibility="internal",
        category="scenic",
        minio_object_key="8/v2/doc.md",
        md_object_key="8/v2/content.md",
        parse_status="ready",
        is_enabled=0,
        is_deleted=0,
        destination_path="/云南/大理",
        valid_from=date(2026, 1, 1),
    )
    db.get.return_value = doc
    db.scalar.return_value = KbDocumentVersion(
        doc_id=8,
        version=2,
        status="active",
        chunk_count=1,
        entity_count=1,
        image_count=0,
        minio_object_key=doc.minio_object_key,
        md_object_key=doc.md_object_key,
    )
    db.scalars.return_value = []
    lock = AsyncMock()
    lock.owned.return_value = True

    @asynccontextmanager
    async def locked(doc_id):
        """模拟持有目标文档锁，禁止意外操作其他 ID。"""
        assert doc_id == 8
        yield lock

    monkeypatch.setattr(maintenance, "_document_lock", locked)
    monkeypatch.setattr(document_service, "doc_distributed_lock", locked)
    monkeypatch.setattr(document_service, "bump_qa_cache_epoch", AsyncMock(return_value=True))
    monkeypatch.setattr(maintenance, "bump_qa_cache_epoch", AsyncMock(return_value=True))
    monkeypatch.setattr(maintenance, "ensure_milvus_collection", AsyncMock())
    monkeypatch.setattr(maintenance, "read_object_bytes", AsyncMock(return_value="三塔".encode()))
    return db


def test_submit_logs_and_dispatches(phase1_api, storage, monkeypatch):
    """提交审计先于派发，报告不含确认文字和原文。"""
    client, db, _ = phase1_api
    monkeypatch.setattr(service, "save_report", AsyncMock())
    monkeypatch.setattr(tasks, "dispatch", AsyncMock())
    response = client.post(
        URL + "cleanup",
        headers=_auth(db, "admin"),
        json={"targets": [TARGET], "confirmation": "确认清理"},
    )
    assert response.status_code == 200
    report = response.json()["data"]
    assert report["status"] == "queued" and report["total"] == 1
    assert storage.add.call_args.args[0].detail == {"targets": [TARGET]}
    assert tasks.dispatch.await_args.args[1] == report["job_id"]


async def test_inspect_partial_failure(storage, monkeypatch):
    """Milvus 为空且图谱不可用时不能将未知边数伪装成零。"""
    monkeypatch.setattr(maintenance, "_vectors", Mock(return_value=(0, True)))
    monkeypatch.setattr(maintenance, "_edges", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(maintenance, "_objects", Mock(return_value=["MinIO 原文件缺失"]))
    item = Item(**TARGET)
    await maintenance.inspect_document(item)
    assert item.status == "warning" and item.edges is None
    assert (item.actual_chunks, item.expected_chunks) == (0, 1)
    assert all(store in str(item.issues) for store in ("Neo4j", "Milvus", "MinIO"))
    storage.commit.assert_not_awaited()


async def test_historical_refs_include_archives(storage, monkeypatch):
    """来源以全版本流水为准，归档版本存在则不报错，缺失版本计入总数。"""

    async def refs():
        """模拟 MongoDB 按来源对去重的游标。"""
        for version in (1, 2, 3):
            yield {"_id": {"id": 8, "v": version}}

    mongo = MagicMock()
    mongo.chat_messages.aggregate.return_value = refs()
    monkeypatch.setattr(maintenance, "get_mongo_db", lambda: mongo)
    storage.execute.return_value = MagicMock()
    storage.execute.return_value.all.return_value = [(8, 1), (8, 2)]
    assert await maintenance.inspect_history() == 1
    mongo.chat_messages.delete_many.assert_not_called()


async def test_rebuild_existing_primary_keys(storage, monkeypatch):
    """重建不先删索引，保持原版本、内部权限与禁用状态，BM25 由服务端生成。"""
    client = MagicMock()
    client.upsert.return_value = {"upsert_count": 1}
    monkeypatch.setattr(vector_writer, "get_milvus_client", lambda: client)
    monkeypatch.setattr(maintenance, "get_milvus_client", lambda: client)
    iterator = client.query_iterator.return_value
    iterator.next.side_effect = lambda: (
        [] if iterator.next.call_count > 1 else client.upsert.call_args.args[1]
    )
    embedding = AsyncMock()
    embedding.aembed_texts.return_value = [[0.1] * vector_writer.get_settings().EMBED_DIM]
    item = Item(**TARGET)
    await maintenance.rebuild_index(item, embedding)
    row = client.upsert.call_args.args[1][0]
    assert row["chunk_id"] == "8_v2_0001" and "sparse_vector" not in row
    assert row["visibility"] == "internal" and row["is_enabled"] is False
    assert item.actual_chunks == item.expected_chunks == 1
    assert client.query_iterator.call_args.kwargs["consistency_level"] == "Strong"
    client.delete.assert_not_called()
    client.insert.assert_not_called()
    iterator.close.assert_called_once()
    maintenance.bump_qa_cache_epoch.assert_awaited_once()
    storage.commit.assert_not_awaited()


@pytest.mark.parametrize("reason", ["deleted", "changed", "count"])
async def test_rebuild_rejects_changed_state(storage, reason):
    """版本不再可用或分块数量变化时，不生成向量或刷新缓存。"""
    if reason == "deleted":
        storage.get.return_value.is_deleted = 1
    elif reason == "changed":
        storage.get.return_value.current_version = 3
    else:
        storage.scalar.return_value.chunk_count = 4
    model = AsyncMock()
    item = Item(**TARGET)
    await maintenance.rebuild_index(item, model)
    assert item.status in ("failed", "skipped")
    model.aembed_texts.assert_not_awaited()
    maintenance.bump_qa_cache_epoch.assert_not_awaited()


@pytest.mark.parametrize("pending,version", [(2, 2), (None, 1)])
async def test_cleanup_checks_version_in_lock(storage, pending, version):
    """入库中或版本已变化时即使确认过也不得提交删除。"""
    storage.scalar.return_value = pending
    with pytest.raises(BusinessError) as error:
        await document_service.DocumentService(storage).mark_deleted(8, 1, None, "trace", version)
    assert error.value.code == 40901
    storage.commit.assert_not_awaited()
    assert not storage.get.return_value.is_deleted


async def test_cleanup_retries_only_physical_assets(storage, monkeypatch):
    """一次物理清理失败后只补做该次已审计的清理，不重复软删除。"""
    storage.scalar.side_effect = [None, {"job_id": "batch1"}]
    monkeypatch.setattr(service, "_check_admin", AsyncMock())
    monkeypatch.setattr(service.asyncio, "sleep", AsyncMock())
    clean = AsyncMock(side_effect=[TimeoutError(), True])
    monkeypatch.setattr(service, "delete_document_assets", clean)
    item = await service._process("cleanup", "batch1", Target(**TARGET), 5, None, "trace", None)
    assert item.status == "ok" and clean.await_count == 2
    storage.commit.assert_awaited_once()
    assert storage.get.return_value.is_deleted and not storage.get.return_value.is_enabled
    assert storage.add.call_args.args[0].action == "doc_delete"
    assert storage.add.call_args.args[0].detail["job_id"] == "batch1"


async def test_cleanup_rejects_other_batch(storage, monkeypatch):
    """即便网关复用 trace_id，也不允许借新任务清理另一次操作已删除的文档。"""
    storage.get.return_value.is_deleted = 1
    storage.scalar.return_value = {"job_id": "other"}
    monkeypatch.setattr(service, "delete_document_assets", AsyncMock())
    with pytest.raises(BusinessError):
        await service._cleanup(Item(**TARGET), 5, None, "trace", "new")
    service.delete_document_assets.assert_not_awaited()


async def test_beat_and_queues(monkeypatch):
    """确保 Beat 只读巡检以及手动入库和维护队列隔离。"""
    schedule = tasks.celery_app.conf.beat_schedule["daily-storage-inspection"]
    assert schedule["task"] == tasks.run_maintenance.name
    assert schedule["options"]["queue"] == "maintenance_queue"
    monkeypatch.setattr(tasks, "get_settings", lambda: SimpleNamespace(TASK_DISPATCH_MODE="celery"))
    publish = Mock()
    monkeypatch.setattr(tasks.run_maintenance, "apply_async", publish)
    for operation in ("rebuild", "cleanup", "inspect"):
        await tasks.dispatch(operation, "abc", MaintenanceRequest(), MagicMock())
        expected = "ingest_queue" if operation == "rebuild" else "maintenance_queue"
        assert publish.call_args.kwargs["queue"] == expected


async def test_batch_isolates_failures(monkeypatch):
    """权限撤销时逐份跳过，不执行清理，任务报告保留所有被拒记录。"""
    report = Report(operation="cleanup")
    monkeypatch.setattr(service, "read_report", AsyncMock(return_value=report))
    monkeypatch.setattr(service, "save_report", AsyncMock())
    monkeypatch.setattr(
        service, "_check_admin", AsyncMock(side_effect=BusinessError(40302, "已撤权"))
    )
    monkeypatch.setattr(service, "_cleanup", AsyncMock())
    body = MaintenanceRequest(
        targets=[TARGET, {"doc_id": 9, "version": 1}], confirmation="确认清理"
    )
    await service.execute("cleanup", report.job_id, body, 5, None, "trace", None)
    assert report.status == "completed" and report.total == 2
    assert [item.status for item in report.items] == ["skipped", "skipped"]
    service._cleanup.assert_not_awaited()


async def test_local_inspection_report(storage, monkeypatch):
    """本地派发贯通报告序列化、指定任务轮询和历史核验，不关闭共享连接池。"""
    snapshots = {}
    redis = MagicMock()
    pipe = redis.pipeline.return_value.__aenter__.return_value
    # redis-py 的管道先同步排队命令，仅 execute 发起异步 I/O。
    pipe.setex = Mock(side_effect=lambda key, ttl, value: snapshots.update({key: value}))
    pipe.execute = AsyncMock()
    redis.get = AsyncMock(side_effect=snapshots.get)
    monkeypatch.setattr(service, "get_redis", lambda: redis)
    monkeypatch.setattr(
        tasks, "get_settings", lambda: SimpleNamespace(TASK_DISPATCH_MODE="local_inprocess")
    )
    monkeypatch.setattr(tasks, "_close_clients", AsyncMock())
    monkeypatch.setattr(tasks, "close_mongo", Mock())
    monkeypatch.setattr(service, "inspect_history", AsyncMock(return_value=1))
    monkeypatch.setattr(maintenance, "_vectors", Mock(return_value=(1, True)))
    monkeypatch.setattr(maintenance, "_edges", AsyncMock(return_value=(1, 0)))
    monkeypatch.setattr(maintenance, "_objects", Mock(return_value=[]))
    storage.execute.return_value = [(8, 2)]
    pending = []
    monkeypatch.setattr(tasks, "_track_local_task", lambda coro, name: pending.append(coro))
    ctx = SimpleNamespace(user_id=5, ip="127.0.0.1", trace_id="test")
    queued = await service.submit("inspect", MaintenanceRequest(), ctx)
    assert (await service.read_report("inspect")).status == "queued"
    await pending.pop()
    done = await service.read_report("inspect", queued.job_id)
    assert done.status == "completed" and done.items[0].actual_chunks == 1
    assert done.items[0].status == "ok" and "MongoDB" in done.issues[0]
    assert await service.read_report("cleanup", queued.job_id) is None
    tasks._close_clients.assert_not_awaited()
    tasks.close_mongo.assert_not_called()


async def test_missing_collection_already_clean(monkeypatch):
    """集合已删除时后续资产仍可清理，连接异常不得被错误地当作已删除。"""
    client = Mock()
    client.has_collection.side_effect = [False, TimeoutError()]
    monkeypatch.setattr(vector_writer, "get_milvus_client", lambda: client)
    await vector_writer.VectorWriter.delete_by_doc(8)
    with pytest.raises(TimeoutError):
        await vector_writer.VectorWriter.delete_by_doc(8)
    client.delete.assert_not_called()


async def test_lost_lock_stops_upsert(storage, monkeypatch):
    """向量生成期间失去文档锁，禁止覆盖其他进程正在操作的版本。"""
    client = MagicMock()
    monkeypatch.setattr(vector_writer, "get_milvus_client", lambda: client)
    embedding = AsyncMock()
    embedding.aembed_texts.return_value = [[0.1] * vector_writer.get_settings().EMBED_DIM]
    lock = AsyncMock()
    lock.owned.return_value = False
    chunks = maintenance.MarkdownChunker().chunk("交通", 8, 2, "三塔")
    meta = vector_writer.DocIndexMeta.from_document(storage.get.return_value, 2)
    with pytest.raises(RuntimeError, match="文档锁"):
        await vector_writer.VectorWriter(embedding).embed_and_insert(
            chunks, meta, False, rebuild=True, lock=lock
        )
    client.upsert.assert_not_called()
