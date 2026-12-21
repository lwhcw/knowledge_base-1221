"""M03 Celery Beat 定时维护巡检任务模块（运行于 maintenance_queue）。

所属模块：M03 知识库文档管理（定时巡检层）
核心职责：
    - `check_expired_documents_task`: 每日 00:05（Asia/Shanghai）巡检昨日新过期与 7 天内临期文档；
      若有新过期文档则递增 `tk:cache:qa:epoch` 瞬时逻辑失效热点缓存，并写入 `sys_audit_log`。
    - `reap_stale_processing_tasks`: 每 15 分钟扫描超过 30 分钟仍处于 `processing` 且
      Redis 文档锁已释放的僵死版本记录，将其标记为 `failed` 防止文档永久卡死。
核心对外导出：
    - `check_expired_documents_task`
    - `reap_stale_processing_tasks`
"""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import select

from app.core.trace import generate_trace_id, set_trace_id
from app.db.mysql import close_mysql, get_session_factory
from app.db.redis import close_redis, get_redis
from app.models.document import KbDocument, KbDocumentVersion
from app.services.audit_service import AuditService
from app.services.metadata_sync_service import bump_qa_cache_epoch
from app.tasks.celery_app import celery_app

_SHANGHAI = ZoneInfo("Asia/Shanghai")


async def _run_check_expired() -> dict:
    """执行每日过期巡检、缓存 epoch 失效与审计记录。"""
    today = datetime.now(_SHANGHAI).date()
    yesterday = today - timedelta(days=1)
    soon_deadline = today + timedelta(days=7)
    trace_id = generate_trace_id()
    set_trace_id(trace_id)

    try:
        async with get_session_factory().begin() as db:
            expired_ids = list(
                await db.scalars(
                    select(KbDocument.id).where(
                        KbDocument.is_deleted == 0,
                        KbDocument.is_enabled == 1,
                        KbDocument.valid_to == yesterday,
                    )
                )
            )
            expiring_7d_ids = list(
                await db.scalars(
                    select(KbDocument.id).where(
                        KbDocument.is_deleted == 0,
                        KbDocument.is_enabled == 1,
                        KbDocument.valid_to.is_not(None),
                        KbDocument.valid_to >= today,
                        KbDocument.valid_to <= soon_deadline,
                    )
                )
            )
            if expired_ids:
                await AuditService.record(
                    db,
                    user_id=None,
                    action="doc_expire_check",
                    target_type="document",
                    target_id="batch",
                    trace_id=trace_id,
                    detail={
                        "expired_doc_ids": expired_ids,
                        "expiring_7d_count": len(expiring_7d_ids),
                    },
                )
        if expired_ids:
            # 昨日新过期文档可能仍残留在热点问答缓存中，递增 epoch 立即逻辑失效
            await bump_qa_cache_epoch()
        return {
            "expired_count": len(expired_ids),
            "expired_doc_ids": expired_ids,
            "expiring_7d_count": len(expiring_7d_ids),
        }
    finally:
        await close_redis()
        await close_mysql()


async def _run_reap_stale_processing() -> dict:
    """回收超时 >30 分钟且 Redis 文档锁已不存在的僵死 `processing` 版本记录。"""
    cutoff = datetime.now(_SHANGHAI).replace(tzinfo=None) - timedelta(minutes=30)
    reaped: list[dict[str, int]] = []
    redis = get_redis()

    try:
        async with get_session_factory().begin() as db:
            stale_versions = list(
                await db.scalars(
                    select(KbDocumentVersion).where(
                        KbDocumentVersion.status == "processing",
                        KbDocumentVersion.created_at < cutoff,
                    )
                )
            )
            for ver in stale_versions:
                # 若锁仍存在说明 Worker 仍在运行并续期，禁止误杀正常长文档解析
                if await redis.exists(f"tk:lock:doc:{ver.doc_id}"):
                    continue
                ver.status = "failed"
                ver.error_msg = "解析任务异常中断超时，请点击重试"
                doc = await db.get(KbDocument, ver.doc_id, with_for_update=True)
                if doc and doc.current_version == ver.version and doc.parse_status == "processing":
                    doc.parse_status = "failed"
                    doc.error_msg = ver.error_msg
                reaped.append({"doc_id": ver.doc_id, "version": ver.version})
        if reaped:
            logger.warning("已回收僵死解析任务: {}", reaped)
        return {"reaped_count": len(reaped), "reaped": reaped}
    finally:
        await close_redis()
        await close_mysql()


@celery_app.task(name="app.tasks.beat_tasks.check_expired_documents_task")
def check_expired_documents_task() -> dict:
    """Celery Beat 定时任务：每日凌晨 00:05 巡检新过期文档并失效热点缓存。"""
    return asyncio.run(_run_check_expired())


@celery_app.task(name="app.tasks.beat_tasks.reap_stale_processing_tasks")
def reap_stale_processing_tasks() -> dict:
    """Celery Beat 定时任务：每 15 分钟回收超时无锁僵死解析任务。"""
    return asyncio.run(_run_reap_stale_processing())
