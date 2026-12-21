from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator

from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode

_redis_client: Redis | None = None


def get_redis() -> Redis:
    global _redis_client
    if _redis_client is None:
        settings = get_settings()
        _redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


async def ping_redis() -> bool:
    client = get_redis()
    return bool(await client.ping())


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


@asynccontextmanager
async def doc_distributed_lock(doc_id: int, ttl_seconds: int = 600) -> AsyncGenerator[None, None]:
    """按 doc_id 加 Redis 分布式锁（tk:lock:doc:{doc_id}），防止并发版本替换错乱。"""
    client = get_redis()
    lock = client.lock(f"tk:lock:doc:{doc_id}", timeout=ttl_seconds, blocking=False)
    acquired = await lock.acquire(blocking=False)
    if not acquired:
        raise BusinessError(ErrorCode.DOC_LOCKED, "文档正在解析或版本替换中，请稍后重试")
    try:
        yield
    finally:
        try:
            await lock.release()
        except Exception:
            pass
