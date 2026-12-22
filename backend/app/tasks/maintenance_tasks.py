"""M03/M04 维护任务，导出 Celery 任务 run_maintenance 和双模式派发函数 dispatch。"""

import asyncio

from loguru import logger

from app.core.config import get_settings
from app.core.security import RequestContext
from app.core.trace import generate_trace_id, set_trace_id
from app.db.mongo import close_mongo
from app.db.mysql import close_mysql
from app.db.neo4j import close_neo4j
from app.db.redis import close_redis
from app.providers import ProviderFactory, get_provider_factory
from app.schemas.maintenance import MaintenanceRequest, Operation, Report
from app.services.maintenance_service import execute, read_report, save_report
from app.tasks.celery_app import celery_app
from app.tasks.ingest_tasks import _LOCAL_INGEST_SEMAPHORE, _close_clients, _track_local_task


async def _run(
    operation: Operation,
    job_id: str | None,
    payload: dict,
    user_id: int | None,
    ip: str | None,
    trace_id: str,
    *,
    local: bool,
) -> None:
    """按队列生命周期管理连接，进程内禁止关闭 FastAPI 共享资源。"""
    set_trace_id(trace_id)
    factory = None
    with logger.contextualize(trace_id=trace_id, operation=operation, job_id=job_id):
        try:
            body = MaintenanceRequest.model_validate(payload)
            if job_id is None and operation == "inspect":
                # Beat 与手动任务使用相同的报告存储，重试时沿用首次创建的任务号。
                report = Report(operation=operation)
                job_id = report.job_id
                await save_report(report, initial=True)
            if operation == "rebuild":
                factory = get_provider_factory() if local else ProviderFactory()
            model = factory.get_embedding_model() if factory else None
            for attempt in range(4):
                try:
                    await execute(operation, job_id, body, user_id, ip, trace_id, model)
                    return
                except Exception as exc:
                    logger.bind(error_type=type(exc).__name__, attempt=attempt).warning(
                        "维护任务中断"
                    )
                    if attempt == 3:
                        raise
                    await asyncio.sleep(2**attempt)
        except (Exception, asyncio.CancelledError) as exc:
            if job_id:
                report = await read_report(operation, job_id)
                if report:
                    report.status = "failed"
                    report.issues.append(f"任务未完成（{type(exc).__name__}）")
                    await save_report(report)
            logger.bind(error_type=type(exc).__name__).error("知识库维护失败")
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not local:
                raise RuntimeError(f"维护失败（{type(exc).__name__}）") from None
        finally:
            if not local:
                # Celery 在独立 asyncio.run 中执行，连接不能跨事件循环复用。
                close_mongo()
                if factory:
                    await _close_clients(factory.close_all)
                await _close_clients(close_redis, close_neo4j, close_mysql)


@celery_app.task(acks_late=True, reject_on_worker_lost=True)
def run_maintenance(
    operation: Operation = "inspect",
    job_id: str | None = None,
    payload: dict | None = None,
    user_id: int | None = None,
    ip: str | None = None,
    trace_id: str | None = None,
) -> None:
    """消费维护任务，Beat 无参数调用只允许只读巡检。"""
    asyncio.run(
        _run(
            operation,
            job_id,
            payload or {},
            user_id,
            ip,
            trace_id or generate_trace_id(),
            local=False,
        )
    )


async def dispatch(
    operation: Operation, job_id: str, body: MaintenanceRequest, ctx: RequestContext
) -> None:
    """重建走入库队列，其余走维护队列；本地重建复用现有 GPU 并发限制。"""
    args = (operation, job_id, body.model_dump(), ctx.user_id, ctx.ip, ctx.trace_id)
    if get_settings().TASK_DISPATCH_MODE == "local_inprocess":

        async def local_run() -> None:
            """将耗时工作移出 HTTP 请求，按入库资源上限调度重建。"""
            if operation == "rebuild":
                async with _LOCAL_INGEST_SEMAPHORE:
                    await _run(*args, local=True)
            else:
                await _run(*args, local=True)

        _track_local_task(local_run(), name=f"maintenance_{job_id}")
        return
    queue = "ingest_queue" if operation == "rebuild" else "maintenance_queue"
    await asyncio.to_thread(run_maintenance.apply_async, args=args, queue=queue, task_id=job_id)
