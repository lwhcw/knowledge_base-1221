"""M04 首次入库与原子切版，导出 IngestPipeline、IngestSummary 与文档锁占用异常。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath

from loguru import logger
from redis.exceptions import LockError, RedisError
from sqlalchemy import select, update

from app.core.config import get_settings
from app.db.minio import put_object_bytes, read_object_bytes
from app.db.mysql import get_session_factory
from app.db.redis import get_redis
from app.ingestion.chunker import MarkdownChunker
from app.ingestion.converter import (
    UPLOAD_FORMAT_ERROR_MSG,
    CorruptedFileError,
    DocumentConverter,
    EmptyContentError,
    UnsupportedFileFormatError,
)
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.image_processor import ImageProcessor
from app.ingestion.kg_extractor import KGExtractionError, KGExtractor
from app.ingestion.vector_writer import DocIndexMeta, VectorWriter
from app.models.dictionary import DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion

MAX_FILE_BYTES = 50 * 1024 * 1024
TERMINAL_ERRORS = (CorruptedFileError, EmptyContentError, UnsupportedFileFormatError)


class DocumentLockBusy(Exception):
    """另一任务已取得同一文档的锁，当前任务应延迟重试。"""


@dataclass(frozen=True)
class IngestSummary:
    """记录本次入库交付状态与资产数量，供 Worker 返回任务结果。"""

    status: str
    chunk_count: int = 0
    entity_count: int = 0
    image_count: int = 0


@asynccontextmanager
async def _document_lock(doc_id: int):
    """持有 600 秒的 Redis 令牌锁，每 200 秒仅为仍持有的令牌续期。"""
    lock = get_redis().lock(f"tk:lock:doc:{doc_id}", timeout=600, blocking=False)
    if not await lock.acquire():
        raise DocumentLockBusy()

    async def renew() -> None:
        """持续续期，失去令牌后主动取消仍在执行的编排。"""
        while True:
            await asyncio.sleep(200)
            try:
                await lock.extend(600, replace_ttl=True)
            except RedisError as error:
                logger.bind(doc_id=doc_id, error_type=type(error).__name__).error("文档锁续期失败")
                owner.cancel()
                return

    owner = asyncio.current_task()
    watchdog = asyncio.create_task(renew())
    try:
        yield lock
    finally:
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        try:
            await lock.release()
        except RedisError as error:
            logger.bind(doc_id=doc_id, error_type=type(error).__name__).warning("文档锁释放未确认")


class IngestPipeline:
    """在文档锁内准备索引、提交当前版本，并从已提交状态恢复收尾。"""

    def __init__(self, vector: VectorWriter, graph: GraphWriter, extractor: KGExtractor) -> None:
        """复用注入的索引写入器和抽取器供单个 Worker 任务使用。"""
        self.vector = vector
        self.graph = graph
        self.extractor = extractor
        self.settings = get_settings()
        self.sessions = get_session_factory()
        self.images = ImageProcessor(self.sessions)

    async def run(
        self,
        doc_id: int,
        version: int,
        is_replace: bool,
        *,
        last_attempt: bool,
        enqueue_cleanup: Callable[[int, int], Awaitable[None]],
    ) -> IngestSummary:
        """写入目标版本；失败时按 MySQL 提交状态回收暂存或交由 Worker 重试收尾。"""
        async with _document_lock(doc_id) as lock:
            async with self.sessions.begin() as db:
                document, record = await self._load(db, doc_id, version)
                if not document or document.is_deleted or not record or record.status == "failed":
                    return IngestSummary("skipped")
                current_version = document.current_version
                committed = (
                    record.status == "active"
                    and current_version == version
                    or is_replace
                    and record.status == "archived"
                    and current_version > version
                )
                if not committed:
                    if record.status not in {"pending", "processing"} or (
                        version <= current_version if is_replace else version != current_version
                    ):
                        return IngestSummary("skipped")
                    record.status = "processing"
                    if not is_replace:
                        document.parse_status = "processing"
                summary = IngestSummary(
                    "ready", record.chunk_count, record.entity_count, record.image_count
                )
            if not committed:
                try:
                    summary = await self._stage_and_activate(document, record, lock)
                except (Exception, asyncio.CancelledError) as error:
                    # COMMIT 的响应可能丢失。补偿必须从独立事务确认目标仍处于 processing。
                    if await lock.owned():
                        terminal = not isinstance(error, asyncio.CancelledError) and (
                            last_attempt or isinstance(error, TERMINAL_ERRORS)
                        )
                        await self._rollback_staging(doc_id, version, error, terminal)
                    raise
            # 重入可能重复 INCR 和派发。两步均可重放，也不会重新解析已提交的版本。
            await self._bump_epoch()
            if is_replace:
                async with self.sessions() as db:
                    old_version = await db.scalar(
                        select(KbDocumentVersion.version)
                        .where(
                            KbDocumentVersion.doc_id == doc_id,
                            KbDocumentVersion.version < version,
                            KbDocumentVersion.status == "archived",
                        )
                        .order_by(KbDocumentVersion.version.desc())
                        .limit(1)
                    )
                if old_version is not None:
                    await self.vector.set_version_enabled(doc_id, old_version, False)
                    await self.graph.set_version_enabled(doc_id, old_version, False)
                    await enqueue_cleanup(doc_id, old_version)
            return summary

    @staticmethod
    async def _locked_version(db, doc_id: int, version: int) -> KbDocumentVersion | None:
        """锁定指定版本流水，调用方先取得文档行锁以保持锁顺序。"""
        return await db.scalar(
            select(KbDocumentVersion)
            .where(
                KbDocumentVersion.doc_id == doc_id,
                KbDocumentVersion.version == version,
            )
            .with_for_update()
        )

    @staticmethod
    async def _load(db, doc_id: int, version: int):
        """依次锁住文档与版本，避免和上传失败补偿抢写。"""
        document = await db.get(KbDocument, doc_id, with_for_update=True)
        record = await IngestPipeline._locked_version(db, doc_id, version)
        return document, record

    async def _stage_and_activate(
        self, document: KbDocument, record: KbDocumentVersion, lock
    ) -> IngestSummary:
        """重建目标版本资产，准备索引可读后用同一事务提交主表与版本状态。"""
        doc_id, version = document.id, record.version
        await self.vector.delete_by_version(doc_id, version)
        await self.graph.delete_by_version(doc_id, version)
        async with self.sessions.begin() as db:
            await self.images.discard_staged(db, doc_id, version)
        raw = await read_object_bytes(
            self.settings.MINIO_BUCKET_RAW, record.minio_object_key, MAX_FILE_BYTES + 1
        )
        if len(raw) > MAX_FILE_BYTES:
            raise CorruptedFileError("归档原文件超过 50MB")
        file_ext = PurePosixPath(record.minio_object_key).suffix[1:].lower()
        # 传入 MySQL 真实 visibility，强制 internal 文档仅允许内网 MinerU 解析、严禁上传云端
        converted = await asyncio.to_thread(
            DocumentConverter.convert_with_assets,
            raw,
            file_ext,
            record.file_name,
            visibility=document.visibility,
        )
        markdown, image_count = (
            await self.images.process_markdown(
                converted.markdown,
                doc_id,
                version,
                document.visibility,
                zip_images=converted.zip_images,
            )
            if converted.zip_images
            else await self.images.process_markdown(
                converted.markdown, doc_id, version, document.visibility
            )
        )
        chunks = await asyncio.to_thread(
            MarkdownChunker().chunk, markdown, doc_id, version, document.title
        )
        if not chunks:
            raise EmptyContentError("Markdown 没有可入库的正文切片")
        md_key = f"{doc_id}/v{version}/content.md"
        await put_object_bytes(
            self.settings.MINIO_BUCKET_MD, md_key, markdown.encode(), "text/markdown; charset=utf-8"
        )
        meta = DocIndexMeta.from_document(document, version)
        if await self.vector.embed_and_insert(chunks, meta, initial_enabled=False) != len(chunks):
            raise RuntimeError("Milvus 切片写入不完整")
        async with self.sessions() as db:
            destinations = list(
                await db.scalars(select(DictDestination).where(DictDestination.is_enabled == 1))
            )
        kg = await self.extractor.extract_and_normalize(
            chunks, document.destination_path, destinations
        )
        # 严格双路入库完整性校验：所有图谱批次必须全部成功；正常空图谱（批次全成功且结果为空）允许通过。
        if kg.succeeded_batches != kg.total_batches:
            raise KGExtractionError(
                f"图谱抽取未全部完成（成功 {kg.succeeded_batches}/{kg.total_batches} 批）",
                batch_index=kg.succeeded_batches + 1,
                total_batches=kg.total_batches,
                succeeded_batches=kg.succeeded_batches,
                error_type="IncompleteKGExtraction",
            )
        edge_count = await self.graph.upsert_kg(kg, meta, initial_enabled=False)
        if edge_count != len(kg.relations):
            raise RuntimeError(
                f"Neo4j 写入关系数量不匹配（预期 {len(kg.relations)}，实际 {edge_count}）"
            )
        async with self.sessions.begin() as db:
            current, target = await self._load(db, doc_id, version)
            if (
                not current
                or current.is_deleted
                or current.current_version != document.current_version
                or not target
                or target.status != "processing"
            ):
                raise RuntimeError("入库期间文档状态已变化")
            previous = None
            if current.current_version != version:
                previous = await self._locked_version(db, doc_id, current.current_version)
                if not previous or previous.status not in {"active", "failed"}:
                    raise RuntimeError("当前版本状态无法支持切换")
            if not await lock.owned():
                raise LockError("入库已失去文档锁")
            if current.is_enabled:
                if await self.vector.set_version_enabled(doc_id, version, True) != len(chunks):
                    raise RuntimeError("Milvus 未确认新版所有切片已启用")
                if await self.graph.set_version_enabled(doc_id, version, True) != edge_count:
                    raise RuntimeError("Neo4j 未确认新版所有关系可读")
            if not await self.vector.is_version_readable(
                doc_id, version, bool(current.is_enabled), len(chunks)
            ):
                raise RuntimeError("Milvus 未确认新版所有切片可读")
            # 图片清单和文档同时生效，M07 连管理预览签名也无法访问仍在暂存的图片。
            if image_count:
                activated = await db.execute(
                    update(KbDocumentImage)
                    .where(
                        KbDocumentImage.doc_id == doc_id,
                        KbDocumentImage.version == version,
                        KbDocumentImage.is_deleted == 1,
                    )
                    .values(is_deleted=0, visibility=current.visibility)
                )
                if activated.rowcount != image_count:
                    raise RuntimeError("未确认所有新版图片已归档")
            # MySQL 提交是唯一生效点，M05 只认 current_version 和 ready。
            if previous and previous.status == "active":
                previous.status = "archived"
            current.current_version = version
            current.minio_object_key = target.minio_object_key
            current.md_object_key = target.md_object_key = md_key
            current.file_ext, current.file_size = file_ext, len(raw)
            current.updated_by = target.created_by
            current.parse_status, target.status = "ready", "active"
            current.error_msg = target.error_msg = None
            target.chunk_count, target.entity_count, target.image_count = (
                len(chunks),
                len(kg.entities),
                image_count,
            )
            # 各行仍被 MySQL 锁住，此处确认 Redis 令牌后才允许事务提交。
            await db.flush()
            if not await lock.owned():
                raise LockError("提交前已失去文档锁")
        return IngestSummary("ready", len(chunks), len(kg.entities), image_count)

    async def _rollback_staging(
        self, doc_id: int, version: int, error: BaseException, terminal: bool
    ) -> None:
        """确认尚未提交后回收暂存索引；死信在 MySQL 留下可读失败原因。"""
        async with self.sessions.begin() as db:
            document, record = await self._load(db, doc_id, version)
            if not document or not record or record.status != "processing":
                return
            for writer in (self.vector, self.graph):
                try:
                    await writer.delete_by_version(doc_id, version)
                except Exception as cleanup_error:  # noqa: BLE001 - 尽力清理各索引并保留原入库异常
                    logger.bind(doc_id=doc_id, error_type=type(cleanup_error).__name__).error(
                        "暂存索引回收未确认"
                    )
            try:
                await self.images.discard_staged(db, doc_id, version)
            except Exception as cleanup_error:  # noqa: BLE001 - 图片仍处于不可访问状态，保留清单供重试
                logger.bind(doc_id=doc_id, error_type=type(cleanup_error).__name__).error(
                    "暂存图片回收未确认"
                )
            if terminal:
                # 仅记录结构化错误类型，避免将文档正文或模型/存储密钥输出到日志。
                logger.bind(
                    doc_id=doc_id,
                    version=version,
                    error_type=type(error).__name__,
                ).error("文档入库最终失败")
                # 对齐 AGENTS.md 与 M03 §5.3：解析最终失败时向 B 端统一展示固定文案，真实原因留存任务日志
                message = UPLOAD_FORMAT_ERROR_MSG
                record.status = "failed"
                record.error_msg = message
                # 替换失败只登记在新版流水，在线旧版继续保持 ready。
                if document.current_version == version:
                    document.parse_status = "failed"
                    document.error_msg = message

    @staticmethod
    async def _bump_epoch() -> None:
        """提交后递增热点缓存版本，短时不可用时再次尝试。"""
        for attempt in range(3):
            try:
                await get_redis().incr("tk:cache:qa:epoch")
                return
            except RedisError:
                if attempt == 2:
                    logger.error("提交后递增 QA 缓存 epoch 失败")
                    raise
                await asyncio.sleep(0.2)
