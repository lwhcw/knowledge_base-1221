"""M04 首次入库 Celery 入口，导出运行于 ingest_queue 的 ingest_document_task。"""

import asyncio
from dataclasses import asdict
from random import uniform

from loguru import logger

from app.core.trace import set_trace_id
from app.db.mysql import close_mysql
from app.db.neo4j import close_neo4j
from app.db.redis import close_redis
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.kg_extractor import KGExtractor
from app.ingestion.pipeline import TERMINAL_ERRORS, DocumentLockBusy, IngestPipeline
from app.ingestion.vector_writer import VectorWriter
from app.providers.factory import ProviderFactory
from app.tasks.celery_app import celery_app


async def _run(doc_id: int, version: int, is_replace: bool, last_attempt: bool) -> dict:
    """在同一事件循环内执行任务，结束时回收其异步连接与模型客户端。"""
    factory = ProviderFactory()
    try:
        pipeline = IngestPipeline(
            VectorWriter(factory.get_embedding_model()),
            GraphWriter(),
            KGExtractor(factory.get_chat_model("kg")),
        )
        return asdict(await pipeline.run(doc_id, version, is_replace, last_attempt=last_attempt))
    finally:
        for close in (factory.close_all, close_redis, close_neo4j, close_mysql):
            try:
                await close()
            except Exception as error:  # noqa: BLE001 - 尽力释放所有客户端，保留原始任务结果
                logger.bind(error_type=type(error).__name__).warning("入库客户端关闭失败")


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
            return asyncio.run(_run(doc_id, version, is_replace, attempts >= self.max_retries))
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
            logger.bind(error_type=type(error).__name__, retries=attempts).warning("首版入库未完成")
            # Broker 结果与日志只保留错误类型，避免存储异常携带地址或认证参数。
            failure = RuntimeError(f"首版入库失败（{type(error).__name__}）")
            if attempts >= self.max_retries:
                raise failure from None
            countdown = 30 * (2**attempts) * uniform(0.9, 1.1)
            raise self.retry(
                exc=failure,
                countdown=countdown,
                max_retries=self.max_retries + lock_waits,
            ) from None
