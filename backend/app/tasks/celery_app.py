"""Celery 5 异步任务应用实例与双队列隔离配置模块。

所属模块：Phase 0 公共基础（异步任务与定时调度层）
核心职责：
    初始化全局 `celery_app` 实例，注册 M04 入库任务，按技术栈与红线 3 要求强制拆分耗时入库队列
    `ingest_queue` 与维护清理/巡检队列 `maintenance_queue`，并注册 Celery Beat
    定时巡检计划（上海时区）。
核心对外导出：
    - celery_app: 全局 Celery 应用实例（供 Worker、Beat 与业务任务装饰器共享）
"""

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_init
from kombu import Queue
from loguru import logger

from app.core.config import get_settings
from app.db.milvus import close_milvus, ensure_milvus_collection_sync

settings = get_settings()

celery_app = Celery(
    "travel_kb",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.tasks.ingest_tasks", "app.tasks.beat_tasks", "app.tasks.maintenance_tasks"],
)


@worker_init.connect
def verify_worker_milvus(**kwargs) -> None:
    """在 Worker 接收任务前核验或创建集合，校验失败时退出进程。"""
    if get_settings().APP_ENV == "test":
        return
    try:
        ensure_milvus_collection_sync()
    except Exception as exc:  # noqa: BLE001 - 任意集合校验失败都必须阻止 Worker 消费
        logger.bind(error_type=type(exc).__name__).critical("Worker 无法确认 Milvus Embedding 元数据")
        # Celery 信号会吞掉普通异常，明确退出才能阻止不兼容 Worker 开始消费。
        raise SystemExit(1) from None
    finally:
        close_milvus()

# 强制拆分 ingest_queue（耗时解析/向量化/图谱）与 maintenance_queue（清理/热同步/巡检），
# 防止大文档批量解析占满 Worker 导致旧版清理、元数据热同步和定时巡检饥饿阻塞
celery_app.conf.update(
    # 业务有效期与每日巡检均以 Asia/Shanghai 为口径，关闭 UTC 避免跨零点日期偏移
    timezone="Asia/Shanghai",
    enable_utc=False,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # 执行完成后再 ACK 且单次仅预取 1 条任务，防止 Worker 异常宕机丢失长耗时任务或造成负载倾斜
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_default_queue="maintenance_queue",
    task_queues=(
        Queue("ingest_queue"),
        Queue("maintenance_queue"),
    ),
    task_routes={
        "app.tasks.ingest_tasks.ingest_document_task": {"queue": "ingest_queue"},
        "app.tasks.ingest_tasks.cleanup_old_version_task": {"queue": "maintenance_queue"},
        "app.tasks.ingest_tasks.delete_document_assets_task": {"queue": "maintenance_queue"},
        "app.tasks.ingest_tasks.sync_metadata_task": {"queue": "maintenance_queue"},
        "app.tasks.beat_tasks.*": {"queue": "maintenance_queue"},
    },
    beat_schedule={
        # 定时巡检不携带写入参数，不会由告警自动触发重建或删除。
        "daily-storage-inspection": {
            "task": "app.tasks.maintenance_tasks.run_maintenance",
            "schedule": crontab(hour=2, minute=30),
            "options": {"queue": "maintenance_queue"},
        },
        # 每日凌晨 00:05（Asia/Shanghai）巡检昨日新过期与临期文档，立即失效热点缓存
        "daily-expiry-check": {
            "task": "app.tasks.beat_tasks.check_expired_documents_task",
            "schedule": crontab(hour=0, minute=5),
            "options": {"queue": "maintenance_queue"},
        },
        # 每 15 分钟回收超时卡死的 processing 任务，避免异常中断导致文档长期锁定
        "reap-stale-processing-tasks": {
            "task": "app.tasks.beat_tasks.reap_stale_processing_tasks",
            "schedule": crontab(minute="*/15"),
            "options": {"queue": "maintenance_queue"},
        },
    },
)
