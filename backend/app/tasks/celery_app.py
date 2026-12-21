from celery import Celery
from celery.schedules import crontab
from kombu import Queue

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "travel_kb",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

# 强制拆分 ingest_queue（耗时解析/向量化/图谱）与 maintenance_queue（清理/热同步/巡检）
celery_app.conf.update(
    timezone="Asia/Shanghai",
    enable_utc=False,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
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
        "daily-expiry-check": {
            "task": "app.tasks.beat_tasks.check_expiring_documents_task",
            "schedule": crontab(hour=2, minute=0),
            "options": {"queue": "maintenance_queue"},
        },
        "reap-stale-processing-tasks": {
            "task": "app.tasks.beat_tasks.reap_stale_processing_tasks",
            "schedule": crontab(minute="*/30"),
            "options": {"queue": "maintenance_queue"},
        },
    },
)
