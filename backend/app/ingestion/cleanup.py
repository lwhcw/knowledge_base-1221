"""M04 归档版本资产清理，导出 cleanup_old_version 供维护队列调用。"""

from loguru import logger
from sqlalchemy import select

from app.core.config import get_settings
from app.db.minio import remove_object
from app.db.mysql import get_session_factory
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.vector_writer import VectorWriter
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion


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
