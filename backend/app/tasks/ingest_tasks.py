"""M04 异步任务入口与双模式派发适配器（支持生产 Celery 队列与本地 FastAPI 进程内执行）。

所属模块：M04 文档入库与异步维护任务（Tasks 层）
核心职责：
    - 保留 Celery 双队列任务定义（`ingest_queue` / `maintenance_queue`），供生产分布式部署直接消费。
    - 提供统一派发适配器（`dispatch_ingest_task` 等），根据 `TASK_DISPATCH_MODE` 配置在
      `celery`（生产）与 `local_inprocess`（本地单进程开发，共享进程内 BGE-M3 与连接池）之间零代码切换。
核心对外导出：
    - `ingest_document_task`、`cleanup_old_version_task`、`delete_document_assets_task`、`sync_metadata_task`
    - `dispatch_ingest_task`、`dispatch_cleanup_old_version_task`、`dispatch_delete_assets_task`、`dispatch_sync_metadata_task`
"""

import asyncio
from collections.abc import Coroutine
from dataclasses import asdict
from random import uniform
from typing import Any
from uuid import uuid4

from loguru import logger

from app.core.config import get_settings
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
from app.providers.factory import ProviderFactory, get_provider_factory
from app.services.metadata_sync_service import MetadataSyncService, bump_qa_cache_epoch
from app.tasks.celery_app import celery_app

# 本地进程内模式并发闸门：最多 2 个文档同时解析/向量化，避免批量上传占满本地 GPU/内存或阻塞在线问答。
_LOCAL_INGEST_SEMAPHORE = asyncio.Semaphore(2)
# 持有运行中的后台 Task 强引用，防止 asyncio 事件循环在任务完成前将其垃圾回收。
_LOCAL_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _track_local_task(coro: Coroutine[Any, Any, Any], *, name: str) -> str:
    """在当前 FastAPI 事件循环中登记后台协程任务并返回可追踪的本地任务 ID。"""
    task_id = f"local_{uuid4().hex[:12]}"
    task = asyncio.create_task(coro, name=f"{name}:{task_id}")
    _LOCAL_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_LOCAL_BACKGROUND_TASKS.discard)
    return task_id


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


# ==============================================================================
# 双模式任务派发适配器（TASK_DISPATCH_MODE=celery | local_inprocess）
# ==============================================================================


async def _run_local_ingest(
    doc_id: int, version: int, is_replace: bool, trace_id: str
) -> None:
    """在 FastAPI 进程内执行文档入库流水线，复用全局模型工厂与数据库连接池。

    Why:
        与 Celery 模式每个任务独立 `asyncio.run()` 不同，本地进程内模式与在线 API 共享同一个
        事件循环与 `ProviderFactory`（BGE-M3 权重仅加载一次），因此结束时**严禁**关闭全局
        MySQL/Neo4j/Redis 连接池或工厂实例。
    """
    set_trace_id(trace_id)
    with logger.contextualize(trace_id=trace_id, doc_id=doc_id, version=version, mode="local_inprocess"):
        async with _LOCAL_INGEST_SEMAPHORE:
            factory = get_provider_factory()
            pipeline = IngestPipeline(
                VectorWriter(factory.get_embedding_model()),
                GraphWriter(),
                KGExtractor(factory.get_chat_model("kg")),
            )

            async def enqueue_cleanup(document_id: int, old_version: int) -> None:
                await dispatch_cleanup_old_version_task(document_id, old_version, trace_id)

            for lock_attempt in range(1, 6):
                try:
                    result = await pipeline.run(
                        doc_id,
                        version,
                        is_replace,
                        last_attempt=True,
                        enqueue_cleanup=enqueue_cleanup,
                    )
                    logger.bind(
                        status=result.status,
                        chunk_count=result.chunk_count,
                        entity_count=result.entity_count,
                        image_count=result.image_count,
                    ).info("进程内文档入库完成")
                    return
                except DocumentLockBusy:
                    if lock_attempt >= 5:
                        logger.warning("进程内入库等待文档锁超时，放弃本次执行")
                        return
                    logger.bind(lock_attempt=lock_attempt).info("文档分布式锁忙碌，5 秒后重试")
                    await asyncio.sleep(5)
                except TERMINAL_ERRORS as error:
                    logger.bind(error_type=type(error).__name__).warning(
                        "文档格式不可重试，已终止进程内入库"
                    )
                    return
                except Exception as error:  # noqa: BLE001 - 后台协程兜底捕获，防止未处理异常刷屏
                    # pipeline.run(last_attempt=True) 已在提交前完成暂存回滚并标记目标版本 failed；
                    # 日志仅记录错误类型，避免泄露文档正文或模型密钥。
                    logger.bind(error_type=type(error).__name__).error("进程内文档入库失败")
                    return


async def dispatch_ingest_task(
    doc_id: int, version: int, is_replace: bool, trace_id: str
) -> str:
    """按 `TASK_DISPATCH_MODE` 派发文档入库任务，返回任务追踪 ID。"""
    if get_settings().TASK_DISPATCH_MODE == "local_inprocess":
        return _track_local_task(
            _run_local_ingest(doc_id, version, is_replace, trace_id),
            name=f"ingest_doc_{doc_id}_v{version}",
        )
    task = await asyncio.to_thread(
        ingest_document_task.apply_async,
        (doc_id, version, is_replace, trace_id),
        queue="ingest_queue",
    )
    return task.id


async def dispatch_cleanup_old_version_task(
    doc_id: int, old_version: int, trace_id: str
) -> str:
    """按 `TASK_DISPATCH_MODE` 派发归档旧版本清理任务，返回任务追踪 ID。"""
    if get_settings().TASK_DISPATCH_MODE == "local_inprocess":

        async def _run_local_cleanup() -> None:
            set_trace_id(trace_id)
            with logger.contextualize(
                trace_id=trace_id, doc_id=doc_id, version=old_version, mode="local_inprocess"
            ):
                try:
                    cleaned = await cleanup_old_version(doc_id, old_version)
                    logger.bind(cleaned=cleaned).info("进程内旧版本清理完成")
                except Exception as error:  # noqa: BLE001
                    logger.bind(error_type=type(error).__name__).error(
                        f"进程内旧版本清理失败：{error}"
                    )

        return _track_local_task(
            _run_local_cleanup(),
            name=f"cleanup_doc_{doc_id}_v{old_version}",
        )
    task = await asyncio.to_thread(
        cleanup_old_version_task.apply_async,
        (doc_id, old_version, trace_id),
        queue="maintenance_queue",
    )
    return task.id


async def dispatch_delete_assets_task(doc_id: int, trace_id: str) -> str:
    """按 `TASK_DISPATCH_MODE` 派发文档软删除后的五库资产物理清理任务。"""
    if get_settings().TASK_DISPATCH_MODE == "local_inprocess":

        async def _run_local_delete() -> None:
            set_trace_id(trace_id)
            with logger.contextualize(trace_id=trace_id, doc_id=doc_id, mode="local_inprocess"):
                try:
                    deleted = await delete_document_assets(doc_id)
                    logger.bind(deleted=deleted).info("进程内文档资产清理完成")
                except Exception as error:  # noqa: BLE001
                    logger.bind(error_type=type(error).__name__).error(
                        f"进程内文档资产清理失败：{error}"
                    )

        return _track_local_task(
            _run_local_delete(),
            name=f"delete_assets_doc_{doc_id}",
        )
    task = await asyncio.to_thread(
        delete_document_assets_task.apply_async,
        (doc_id, trace_id),
        queue="maintenance_queue",
    )
    return task.id


async def dispatch_sync_metadata_task(
    doc_id: int, version: int, payload: dict | None, trace_id: str
) -> str:
    """按 `TASK_DISPATCH_MODE` 派发元数据实时同步超时后的异步补偿任务。"""
    if get_settings().TASK_DISPATCH_MODE == "local_inprocess":

        async def _run_local_sync() -> None:
            set_trace_id(trace_id)
            with logger.contextualize(
                trace_id=trace_id, doc_id=doc_id, version=version, mode="local_inprocess"
            ):
                try:
                    async with doc_distributed_lock(doc_id):
                        async with get_session_factory().begin() as db:
                            doc = await db.get(KbDocument, doc_id)
                            if not doc or doc.is_deleted or doc.parse_status != "ready":
                                return
                            await MetadataSyncService.sync_document_metadata(
                                db, doc, doc.current_version, timeout_seconds=30.0
                            )
                        await bump_qa_cache_epoch()
                        logger.info("进程内元数据异步补偿完成")
                except Exception as error:  # noqa: BLE001
                    logger.bind(error_type=type(error).__name__).error(
                        f"进程内元数据异步补偿失败：{error}"
                    )

        return _track_local_task(
            _run_local_sync(),
            name=f"sync_meta_doc_{doc_id}_v{version}",
        )
    task = await asyncio.to_thread(
        sync_metadata_task.apply_async,
        (doc_id, version, payload or {}, trace_id),
        queue="maintenance_queue",
    )
    return task.id
