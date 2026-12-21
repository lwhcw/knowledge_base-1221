import asyncio

from loguru import logger
from minio import Minio

from app.core.config import get_settings

_minio_client: Minio | None = None


def get_minio_client() -> Minio:
    global _minio_client
    if _minio_client is None:
        settings = get_settings()
        _minio_client = Minio(
            endpoint=settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            secure=settings.MINIO_SECURE,
        )
    return _minio_client


def ensure_minio_buckets_sync() -> None:
    """幂等创建三个业务私有 Bucket（均保持 Private，不对外公开读）。"""
    settings = get_settings()
    client = get_minio_client()
    for bucket in (
        settings.MINIO_BUCKET_RAW,
        settings.MINIO_BUCKET_MD,
        settings.MINIO_BUCKET_IMAGES,
    ):
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
            logger.info("Created private MinIO bucket '{}'.", bucket)


async def ensure_minio_buckets() -> None:
    await asyncio.to_thread(ensure_minio_buckets_sync)


async def ping_minio() -> bool:
    def _ping() -> bool:
        client = get_minio_client()
        client.list_buckets()
        return True

    return await asyncio.to_thread(_ping)
