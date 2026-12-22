"""M04 已提交版本维护，导出 inspect_document、inspect_history、rebuild_index。"""

import asyncio
from dataclasses import asdict

from loguru import logger
from sqlalchemy import select, tuple_

from app.core.config import get_settings
from app.db.milvus import ensure_milvus_collection, get_milvus_client
from app.db.minio import get_minio_client, read_object_bytes
from app.db.mongo import get_mongo_db
from app.db.mysql import get_session_factory
from app.db.neo4j import get_neo4j_driver
from app.ingestion.chunker import MarkdownChunker
from app.ingestion.pipeline import _document_lock
from app.ingestion.vector_writer import DocIndexMeta, VectorWriter
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.providers import EmbeddingModel
from app.schemas.maintenance import Item
from app.services.metadata_sync_service import bump_qa_cache_epoch


async def inspect_history() -> int:
    """只聚合 MongoDB 来源版本对，按批核对历史流水，返回无对应版本的引用种类数。"""
    # 快照可以合法指向已归档或软删除的版本，不读取对话正文，不按 current_version 过滤。
    cursor = get_mongo_db().chat_messages.aggregate(
        [
            {"$unwind": "$source_doc_refs"},
            {"$group": {"_id": {"id": "$source_doc_refs.doc_id", "v": "$source_doc_refs.version"}}},
        ],
        allowDiskUse=True,
    )
    missing = 0
    batch = set()
    async for row in cursor:
        key = row["_id"]
        if not isinstance(key.get("id"), int) or not isinstance(key.get("v"), int):
            missing += 1
            continue
        batch.add((key["id"], key["v"]))
        if len(batch) >= 500:
            missing += await _missing_versions(batch)
            batch.clear()
    return missing + (await _missing_versions(batch) if batch else 0)


async def _missing_versions(batch: set[tuple[int, int]]) -> int:
    """核对一批版本对，避免为每条历史消息发起一次 MySQL 查询。"""
    columns = (KbDocumentVersion.doc_id, KbDocumentVersion.version)
    async with get_session_factory()() as db:
        rows = await db.execute(select(*columns).where(tuple_(*columns).in_(batch)))
        return len(batch) - len(rows.all())


def _vectors(meta: DocIndexMeta, enabled: bool) -> tuple[int, bool]:
    """以强一致读取核对切片主键序列、数量及检索过滤标量，不拉取正文与向量。"""
    fields = asdict(meta)
    fields.pop("doc_title")
    fields["is_enabled"] = enabled
    iterator = get_milvus_client().query_iterator(
        get_settings().MILVUS_COLLECTION,
        batch_size=500,
        filter=f"doc_id == {meta.doc_id:d} and version == {meta.version:d}",
        output_fields=["chunk_id", *fields],
        consistency_level="Strong",
        timeout=30,
    )
    ids = set()
    valid = True
    try:
        while rows := iterator.next():
            for row in rows:
                ids.add(row["chunk_id"])
                if any(row.get(name) != value for name, value in fields.items()):
                    valid = False
    finally:
        # 迭代器持有服务端查询上下文，异常退出也要释放。
        iterator.close()
    prefix = f"{meta.doc_id}_v{meta.version}_"
    return len(ids), valid and all(f"{prefix}{i:04d}" in ids for i in range(1, len(ids) + 1))


async def _edges(meta: DocIndexMeta, enabled: bool) -> tuple[int, int]:
    """统计当前版本关系与过滤属性不匹配数，管理巡检不返回图谱正文。"""
    async with get_neo4j_driver().session() as session:
        result = await session.run(
            """
            MATCH (:TravelEntity)-[r]->(:TravelEntity)
            WHERE r.doc_id = $doc_id AND r.version = $version
            RETURN count(r) AS total, sum(CASE WHEN r.visibility = $visibility
                AND r.is_enabled = $enabled AND r.valid_from_ts = $valid_from_ts
                AND r.valid_to_ts = $valid_to_ts AND r.category = $category
                AND r.destination_path = $destination_path THEN 0 ELSE 1 END) AS mismatched
            """,
            **asdict(meta),
            enabled=enabled,
        )
        result_row = await result.single(strict=True)
        return result_row["total"], result_row["mismatched"]


def _objects(doc: KbDocument, images: list[KbDocumentImage]) -> list[str]:
    """检查三桶清单和原件大小，区分缺失与存储请求失败，不下载文件。"""
    settings = get_settings()
    client = get_minio_client()
    issues = []
    for label, bucket, key in (
        ("原文件", settings.MINIO_BUCKET_RAW, doc.minio_object_key),
        ("标准 Markdown", settings.MINIO_BUCKET_MD, doc.md_object_key),
    ):
        if not key:
            issues.append(f"MinIO {label}路径缺失")
            continue
        try:
            size = client.stat_object(bucket, key).size
            if not size or (label == "原文件" and size != doc.file_size):
                issues.append(f"MinIO {label}大小异常")
        except Exception as exc:
            if getattr(exc, "code", None) not in ("NoSuchKey", "NoSuchObject", "NotFound"):
                raise
            issues.append(f"MinIO {label}缺失")
    if images:
        keys = {
            obj.object_name
            for obj in client.list_objects(
                settings.MINIO_BUCKET_IMAGES,
                prefix=f"{doc.id}/v{doc.current_version}/",
                recursive=True,
            )
            if obj.size
        }
        missing = sum(img.minio_object_key not in keys for img in images)
        if missing:
            issues.append(f"MinIO 缺失或为空的图片 {missing} 张")
    return issues


async def _current(item: Item) -> tuple[KbDocument, KbDocumentVersion] | None:
    """核对当前已提交版本，返回脱离会话的元数据，避免在外部 IO 期间占用连接。"""
    async with get_session_factory()() as db:
        doc = await db.get(KbDocument, item.doc_id)
        if doc:
            item.title = doc.title
        if (
            not doc
            or doc.is_deleted
            or doc.current_version != item.version
            or doc.parse_status != "ready"
        ):
            item.status = "skipped"
            item.issues.append("文档已删除、版本变化或未就绪")
            return None
        version = await db.scalar(
            select(KbDocumentVersion).where(
                KbDocumentVersion.doc_id == doc.id, KbDocumentVersion.version == item.version
            )
        )
        if not version or version.status != "active":
            item.status = "failed"
            item.issues.append("MySQL 当前版本流水缺失或未激活")
            return None
        item.expected_chunks = version.chunk_count
        if (
            not version.chunk_count
            or not doc.md_object_key
            or doc.md_object_key != version.md_object_key
            or doc.minio_object_key != version.minio_object_key
            or doc.md_object_key != f"{doc.id}/v{item.version}/content.md"
        ):
            item.issues.append("MySQL 文档与版本文件路径或切片统计异常")
        return doc, version


async def inspect_document(item: Item) -> None:
    """独立核对文档的三类外部资产，单个存储不可达时仍报告其余检查结果。"""
    current = await _current(item)
    if not current:
        return
    doc, version = current
    async with get_session_factory()() as db:
        images = list(
            await db.scalars(
                select(KbDocumentImage).where(
                    KbDocumentImage.doc_id == doc.id,
                    KbDocumentImage.version == item.version,
                    KbDocumentImage.is_deleted == 0,
                )
            )
        )
    if len(images) != version.image_count or any(i.visibility != doc.visibility for i in images):
        item.issues.append("MySQL 图片数量或可见性不一致")
    meta = DocIndexMeta.from_document(doc, item.version)
    enabled = bool(doc.is_enabled)
    checks = await asyncio.gather(
        asyncio.to_thread(_vectors, meta, enabled),
        _edges(meta, enabled),
        asyncio.to_thread(_objects, doc, images),
        return_exceptions=True,
    )
    for store, result in zip(("Milvus", "Neo4j", "MinIO"), checks, strict=True):
        if isinstance(result, BaseException):
            logger.bind(doc_id=doc.id, error_type=type(result).__name__).warning(
                "{} 巡检失败", store
            )
            item.issues.append(f"{store} 无法核验（{type(result).__name__}）")
        elif store == "Milvus":
            item.actual_chunks, valid = result
            if item.actual_chunks != version.chunk_count or not valid:
                item.issues.append("Milvus 切片数量、主键或标量不一致")
        elif store == "Neo4j":
            item.edges, mismatched = result
            if mismatched:
                item.issues.append(f"Neo4j 有 {mismatched} 条关系的过滤属性不一致")
            elif not item.edges and version.entity_count:
                item.issues.append("Neo4j 有实体记录但未发现关系，请复核")
        else:
            item.issues.extend(result)
    if item.issues:
        item.status = "warning"


async def rebuild_index(item: Item, embedding: EmbeddingModel) -> None:
    """在可续期文档锁内按原主键恢复当前版本，不修改 MySQL 生效点和图谱图片。"""
    async with _document_lock(item.doc_id) as lock:
        current = await _current(item)
        if not current:
            return
        doc, version = current
        if item.issues:
            item.status = "failed"
            return
        raw = await read_object_bytes(get_settings().MINIO_BUCKET_MD, doc.md_object_key, None)
        chunks = await asyncio.to_thread(
            MarkdownChunker().chunk, raw.decode("utf-8-sig"), doc.id, item.version, doc.title
        )
        if not chunks or len(chunks) != version.chunk_count:
            item.status = "failed"
            item.issues.append("重新分块数量与版本流水不符，请核对分块配置或更新版本")
            return
        # 只修复已提交版本。先验证集合模型锁，缺表时建空表，绝不清空旧集合。
        await ensure_milvus_collection()
        meta = DocIndexMeta.from_document(doc, item.version)
        enabled = bool(doc.is_enabled)
        writer = VectorWriter(embedding)
        await writer.embed_and_insert(chunks, meta, enabled, rebuild=True, lock=lock)
        item.actual_chunks, valid = await asyncio.to_thread(_vectors, meta, enabled)
        if not valid or item.actual_chunks != len(chunks) or not await lock.owned():
            raise RuntimeError("切片完整性或文档锁核验未通过")
        # 缓存只能在已核验的版本恢复后失效，Redis 异常交任务重试。
        if not await bump_qa_cache_epoch():
            raise RuntimeError("索引已写入，缓存失效未确认")
