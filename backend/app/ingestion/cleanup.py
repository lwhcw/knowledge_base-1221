"""M04 归档版本资产清理，导出 cleanup_old_version 供维护队列调用。"""

from loguru import logger
from sqlalchemy import select

from app.core.config import get_settings
from app.db.minio import remove_object, remove_objects_by_prefix
from app.db.mysql import get_session_factory
from app.db.redis import doc_distributed_lock
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.vector_writer import VectorWriter
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.services.metadata_sync_service import bump_qa_cache_epoch


async def cleanup_old_version(doc_id: int, old_version: int) -> bool:
    """复核归档状态后清理指定版本的索引与图片，保留历史原文件及标准 Markdown。"""
    async with get_session_factory().begin() as db:
        eligible = await db.scalar(
            select(KbDocumentVersion.version)
            .join(KbDocument, KbDocument.id == KbDocumentVersion.doc_id)
            .where(
                KbDocumentVersion.doc_id == doc_id,
                KbDocumentVersion.version == old_version,
                KbDocumentVersion.status == "archived",
                KbDocument.current_version != old_version,
            )
        )
        if eligible is None:
            logger.bind(doc_id=doc_id, version=old_version).warning("跳过未确认归档的版本清理")
            return False

        # archived 是终态。所有删除都按版本定位，允许维护队列并发重放而不干扰新版本。
        await VectorWriter.delete_by_version(doc_id, old_version)
        await GraphWriter().delete_by_version(doc_id, old_version)
        images = await db.scalars(
            select(KbDocumentImage).where(
                KbDocumentImage.doc_id == doc_id,
                KbDocumentImage.version == old_version,
                KbDocumentImage.is_deleted == 0,
            )
        )
        bucket = get_settings().MINIO_BUCKET_IMAGES
        for image in images:
            # 图片对象按版本独立存放。移除成功再提交逻辑删除，保证中断后可按原清单重试。
            await remove_object(bucket, image.minio_object_key)
            image.is_deleted = 1
    return True


async def delete_document_assets(doc_id: int) -> bool:
    """文档软删除后彻底物理清理 Milvus、Neo4j 与 MinIO 三桶资产。

    严格遵循 M04 §3.4：
    - 持文档分布式锁 `tk:lock:doc:{doc_id}`，先确认 MySQL `is_deleted == 1`；
    - 清理 Milvus 全版本切片、Neo4j 全版本关系及候选集孤立节点；
    - 递归删除 MinIO `kb-raw-docs` / `kb-parsed-md` / `kb-images` 下 `{doc_id}/` 全部对象；
    - 最后自增 `tk:cache:qa:epoch`。
    """
    settings = get_settings()
    async with doc_distributed_lock(doc_id):
        async with get_session_factory()() as db:
            doc = await db.get(KbDocument, doc_id)
            if not doc or not doc.is_deleted:
                logger.bind(doc_id=doc_id).warning("跳过未软删除文档的资产清理")
                return False

        await VectorWriter.delete_by_doc(doc_id)
        await GraphWriter().delete_by_doc(doc_id)
        prefix = f"{doc_id}/"
        for bucket in (
            settings.MINIO_BUCKET_RAW,
            settings.MINIO_BUCKET_MD,
            settings.MINIO_BUCKET_IMAGES,
        ):
            await remove_objects_by_prefix(bucket, prefix)
        await bump_qa_cache_epoch()
    return True
