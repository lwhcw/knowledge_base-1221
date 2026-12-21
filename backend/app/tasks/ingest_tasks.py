"""M04 Celery 入口，导出入库队列任务 ingest_document_task 与维护队列任务 cleanup_old_version_task。"""

import asyncio
from dataclasses import asdict
from random import uniform

from loguru import logger

from app.core.trace import set_trace_id
from app.db.mysql import close_mysql, get_session_factory
from app.db.neo4j import close_neo4j
from app.db.redis import close_redis, doc_distributed_lock
from app.ingestion.cleanup import cleanup_old_version, delete_document_assets
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.kg_extractor import KGExtractor
from app.ingestion.pipeline import TERMINAL_ERRORS, DocumentLockBusy, IngestPipeline
from app.ingestion.vector_writer import VectorWriter
from app.models.document import KbDocument
from app.providers.factory import ProviderFactory
from app.services.metadata_sync_service import MetadataSyncService, bump_qa_cache_epoch
from app.tasks.celery_app import celery_app


async def _close_clients(*closers) -> None:
    """在任务循环关闭前依次释放异步客户端，关闭失败只记录告警。"""
    for close in closers:
        try:
            await close()
        except Exception as error:  # noqa: BLE001 - 尽力关闭并保留原任务结果
            logger.bind(error_type=type(error).__name__).warning("入库客户端关闭失败")


async def _run(
    doc_id: int, version: int, is_replace: bool, last_attempt: bool, trace_id: str
) -> dict:
    """在同一事件循环内执行任务，结束时回收其异步连接与模型客户端。"""

    async def enqueue_cleanup(document_id: int, old_version: int) -> None:
        """切版提交后将归档版本交给独立维护队列，派发异常由入库任务重试。"""
        await asyncio.to_thread(
            cleanup_old_version_task.apply_async,
            (document_id, old_version, trace_id),
            queue="maintenance_queue",
        )

    factory = ProviderFactory()
    try:
        pipeline = IngestPipeline(
            VectorWriter(factory.get_embedding_model()),
            GraphWriter(),
            KGExtractor(factory.get_chat_model("kg")),
        )
        return asdict(
            await pipeline.run(
                doc_id,
                version,
                is_replace,
                last_attempt=last_attempt,
                enqueue_cleanup=enqueue_cleanup,
            )
        )
    finally:
        await _close_clients(factory.close_all, close_redis, close_neo4j, close_mysql)


@celery_app.task(
    bind=True,
    max_retries=3,
    soft_time_limit=900,
    time_limit=960,
    reject_on_worker_lost=True,
)
def ingest_document_task(
    self, doc_id: int, version: int, is_replace: bool, trace_id: str, lock_waits: int = 0
) -> dict:
    """消费单个入库任务，隔离锁等待次数与三次指数退避失败重试。"""
    attempts = self.request.retries - lock_waits
    set_trace_id(trace_id)
    with logger.contextualize(trace_id=trace_id, doc_id=doc_id, version=version):
        try:
            return asyncio.run(
                _run(doc_id, version, is_replace, attempts >= self.max_retries, trace_id)
            )
        except DocumentLockBusy:
            if lock_waits >= 5:
                raise
            raise self.retry(
                countdown=15,
                kwargs={"lock_waits": lock_waits + 1},
                max_retries=self.max_retries + lock_waits + 1,
            ) from None
        except TERMINAL_ERRORS:
            logger.warning("文档格式不可重试，已结束入库")
            raise
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - Celery 任务统一重试边界
            logger.bind(error_type=type(error).__name__, retries=attempts).warning("入库任务未完成")
            # Broker 结果与日志只保留错误类型，避免存储异常携带地址或认证参数。
            failure = RuntimeError(f"入库任务失败（{type(error).__name__}）")
            if attempts >= self.max_retries:
                raise failure from None
            countdown = 30 * (2**attempts) * uniform(0.9, 1.1)
            raise self.retry(
                exc=failure,
                countdown=countdown,
                max_retries=self.max_retries + lock_waits,
            ) from None


@celery_app.task(
    bind=True, max_retries=3, soft_time_limit=300, time_limit=330, reject_on_worker_lost=True
)
def cleanup_old_version_task(self, doc_id: int, old_version: int, trace_id: str) -> dict:
    """消费单个归档版本清理任务，失败时按 15、30、60 秒退避重试。"""

    async def run() -> bool:
        """无论是否符合清理条件，都在当前任务循环内释放数据库连接。"""
        try:
            return await cleanup_old_version(doc_id, old_version)
        finally:
            await _close_clients(close_neo4j, close_mysql)

    set_trace_id(trace_id)
    with logger.contextualize(trace_id=trace_id, doc_id=doc_id, version=old_version):
        try:
            return {"status": "cleaned" if asyncio.run(run()) else "skipped"}
        except Exception as error:  # noqa: BLE001 - 维护任务独立重试并保留失败日志
            failure = RuntimeError(f"旧版本清理失败（{type(error).__name__}）")
            if self.request.retries >= self.max_retries:
                logger.error(str(failure))
                raise failure from None
            raise self.retry(exc=failure, countdown=15 * 2**self.request.retries) from None


@celery_app.task(
    bind=True, max_retries=3, soft_time_limit=300, time_limit=330, reject_on_worker_lost=True
)
def delete_document_assets_task(self, doc_id: int, trace_id: str) -> dict:
    """维护队列任务：软删除文档后级联清理 Milvus/Neo4j/MinIO 全部资产。"""

    async def run() -> bool:
        try:
            return await delete_document_assets(doc_id)
        finally:
            await _close_clients(close_redis, close_neo4j, close_mysql)

    set_trace_id(trace_id)
    with logger.contextualize(trace_id=trace_id, doc_id=doc_id):
        try:
            return {"status": "deleted" if asyncio.run(run()) else "skipped"}
        except Exception as error:  # noqa: BLE001 - 维护队列统一 3 次退避重试
            failure = RuntimeError(f"文档资产清理失败（{type(error).__name__}）")
            if self.request.retries >= self.max_retries:
                logger.error(str(failure))
                raise failure from None
            raise self.retry(exc=failure, countdown=15 * 2**self.request.retries) from None


@celery_app.task(
    bind=True, max_retries=3, soft_time_limit=120, time_limit=150, reject_on_worker_lost=True
)
def sync_metadata_task(
    self, doc_id: int, version: int, payload: dict | None, trace_id: str
) -> dict:
    """维护队列任务：M03 实时热同步超时/失败时的异步补偿通道。

    严格遵循 M03 §5.2 与 M04 §3.5 防乱序规则：
    获取分布式锁 `tk:lock:doc:{doc_id}` 后，**强制从 MySQL 重读最新 `kb_document`**
    （忽略入参 `payload` 中的旧快照），防止迟到任务把新权限覆盖回旧值。
    """

    async def run() -> dict:
        try:
            async with doc_distributed_lock(doc_id):
                async with get_session_factory().begin() as db:
                    doc = await db.get(KbDocument, doc_id)
                    if not doc or doc.is_deleted or doc.parse_status != "ready":
                        return {"status": "skipped"}
                    result = await MetadataSyncService.sync_document_metadata(
                        db, doc, doc.current_version, timeout_seconds=30.0
                    )
                await bump_qa_cache_epoch()
                return {
                    "status": "synced",
                    "version": doc.current_version,
                    "milvus_updated": result.milvus_updated,
                    "neo4j_updated": result.neo4j_updated,
                    "images_updated": result.images_updated,
                }
        finally:
            await _close_clients(close_redis, close_neo4j, close_mysql)

    set_trace_id(trace_id)
    with logger.contextualize(trace_id=trace_id, doc_id=doc_id, version=version):
        try:
            return asyncio.run(run())
        except Exception as error:  # noqa: BLE001 - 补偿任务按 10/20/40 秒退避重试
            failure = RuntimeError(f"元数据异步补偿失败（{type(error).__name__}）")
            if self.request.retries >= self.max_retries:
                logger.error(str(failure))
                raise failure from None
            raise self.retry(exc=failure, countdown=10 * 2**self.request.retries) from None
