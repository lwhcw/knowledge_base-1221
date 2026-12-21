"""M03/M04 文档元数据零重向量化多库热同步服务。

所属模块：M03 知识库文档管理 & M04 文档入库流水线（维护同步层）
核心职责：
    - 当文档标题、目的地、品类、可见性、有效期或启停状态变更时，无需重新调用 Embedding，
      直接同步 Milvus 标量属性（保留原 `dense_vector` 且省略 `sparse_vector` 交原生 BM25 重算）、
      Neo4j 关系属性与 MySQL `kb_document_image.visibility`。
    - 提供统一的 `bump_qa_cache_epoch()`（递增 `tk:cache:qa:epoch`，失败重试 2 次并记告警日志），
      供 M03 实时热更新、M04 切版与 Beat 过期巡检共用。
核心对外导出：
    - `MetadataSyncResult`
    - `MetadataSyncService`
    - `bump_qa_cache_epoch`
"""

import asyncio
from dataclasses import dataclass

from loguru import logger
from redis.exceptions import RedisError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.milvus import get_milvus_client
from app.db.neo4j import get_neo4j_driver
from app.db.redis import get_redis
from app.ingestion.vector_writer import DocIndexMeta, _FIELDS
from app.models.document import KbDocument, KbDocumentImage

_SYNC_BATCH_SIZE = 200


@dataclass(frozen=True)
class MetadataSyncResult:
    """记录单次多库元数据热同步的写入统计。"""

    milvus_updated: int
    neo4j_updated: int
    images_updated: int


async def bump_qa_cache_epoch() -> bool:
    """递增 Redis 全局热点问答缓存版本号 `tk:cache:qa:epoch`（O(1) 逻辑失效）。

    Returns:
        递增成功返回 `True`，重试 2 次仍失败时记录 `ERROR` 告警并返回 `False`
        （M05 命中缓存时的 MySQL 实时复核仍兜底安全边界）。
    """
    for attempt in range(3):
        try:
            await get_redis().incr("tk:cache:qa:epoch")
            return True
        except RedisError as error:
            if attempt == 2:
                logger.bind(error_type=type(error).__name__).error(
                    "递增 tk:cache:qa:epoch 失败，已达最大重试次数"
                )
                return False
            await asyncio.sleep(0.15)
    return False


class MetadataSyncService:
    """零重向量化同步 Milvus 标量、Neo4j 关系属性与 MySQL 图片可见性。"""

    @staticmethod
    async def sync_document_metadata(
        db: AsyncSession | None,
        document: KbDocument,
        version: int | None = None,
        *,
        timeout_seconds: float = 5.0,
    ) -> MetadataSyncResult:
        """同步指定文档当前版本的全部检索端元数据。

        Args:
            db: 可选 MySQL 异步会话；传入时同步更新 `kb_document_image.visibility`。
            document: 最新的 `KbDocument` ORM 实例（必须来自 MySQL 最新读取）。
            version: 目标版本号，默认取 `document.current_version`。
            timeout_seconds: 单库同步超时上限（秒）。

        Returns:
            `MetadataSyncResult`，包含 Milvus、Neo4j 与图片表的更新计数。
        """
        target_version = version if version is not None else document.current_version
        meta = DocIndexMeta.from_document(document, target_version)
        enabled = bool(document.is_enabled) and not bool(document.is_deleted)

        milvus_count, neo4j_count = await asyncio.gather(
            asyncio.wait_for(
                asyncio.to_thread(
                    MetadataSyncService._sync_milvus_sync,
                    meta,
                    enabled,
                ),
                timeout=timeout_seconds,
            ),
            asyncio.wait_for(
                MetadataSyncService._sync_neo4j(meta, enabled),
                timeout=timeout_seconds,
            ),
        )

        image_count = 0
        if db is not None:
            res = await db.execute(
                update(KbDocumentImage)
                .where(
                    KbDocumentImage.doc_id == document.id,
                    KbDocumentImage.version == target_version,
                    KbDocumentImage.is_deleted == 0,
                )
                .values(visibility=document.visibility)
            )
            image_count = int(res.rowcount or 0)

        return MetadataSyncResult(
            milvus_updated=milvus_count,
            neo4j_updated=neo4j_count,
            images_updated=image_count,
        )

    @staticmethod
    def _sync_milvus_sync(meta: DocIndexMeta, enabled: bool) -> int:
        """分批读取 Milvus 切片并原地 upsert 标量（保留原稠密向量、省略 sparse_vector）。"""
        client = get_milvus_client()
        collection = get_settings().MILVUS_COLLECTION
        safe_title = meta.doc_title.encode()[:256].decode(errors="ignore")
        iterator = client.query_iterator(
            collection,
            batch_size=_SYNC_BATCH_SIZE,
            filter=f"doc_id == {meta.doc_id:d} and version == {meta.version:d}",
            output_fields=_FIELDS,
            consistency_level="Strong",
            timeout=10,
        )
        updated = 0
        try:
            while rows := iterator.next():
                for row in rows:
                    row["doc_title"] = safe_title
                    row["destination_path"] = meta.destination_path
                    row["category"] = meta.category
                    row["visibility"] = meta.visibility
                    row["valid_from_ts"] = meta.valid_from_ts
                    row["valid_to_ts"] = meta.valid_to_ts
                    row["is_enabled"] = enabled
                # upsert payload 严格不含 sparse_vector，由 Milvus 2.5 原生 BM25 Function 自动重算
                result = client.upsert(collection, rows, timeout=10)
                updated += int(result.get("upsert_count", len(rows)))
        finally:
            iterator.close()
        return updated

    @staticmethod
    async def _sync_neo4j(meta: DocIndexMeta, enabled: bool) -> int:
        """同步更新 Neo4j 中该文档版本全部关系的权限、时效、目的地与品类属性。"""
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (:TravelEntity)-[r {doc_id: $doc_id, version: $version}]->(:TravelEntity)
                SET r.visibility = $visibility,
                    r.category = $category,
                    r.destination_path = $destination_path,
                    r.valid_from_ts = $valid_from_ts,
                    r.valid_to_ts = $valid_to_ts,
                    r.is_enabled = $is_enabled,
                    r.doc_title = $doc_title
                RETURN count(r) AS written
                """,
                doc_id=meta.doc_id,
                version=meta.version,
                visibility=meta.visibility,
                category=meta.category,
                destination_path=meta.destination_path,
                valid_from_ts=meta.valid_from_ts,
                valid_to_ts=meta.valid_to_ts,
                is_enabled=enabled,
                doc_title=meta.doc_title,
            )
            record = await result.single(strict=True)
            return int(record["written"])
