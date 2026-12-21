"""Redis 异步客户端与文档级分布式锁封装模块。

所属模块：Phase 0 公共基础（缓存、限流与分布式协调层）
核心职责：
    管理全局复用的 `redis.asyncio.Redis` 客户端，提供探活、连接回收能力，并实现
    红线 3 / D1 要求的按 `doc_id` 隔离的非阻塞分布式锁 `tk:lock:doc:{doc_id}`。
核心对外导出：
    - get_redis: 懒加载获取异步 Redis 客户端单例
    - ping_redis: Redis 连通性探活
    - close_redis: 关闭异步连接并重置全局引用
    - doc_distributed_lock: 文档解析与版本替换专用的非阻塞分布式锁上下文管理器
"""

from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator

from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode

_redis_client: Redis | None = None


def get_redis() -> Redis:
    """懒加载获取全局异步 Redis 客户端单例。

    返回值:
        Redis: 开启 `decode_responses=True`（统一返回 str）的异步客户端实例。
    副作用:
        首次调用时依据 `REDIS_URL` 初始化模块级 `_redis_client`。
    """
    global _redis_client
    if _redis_client is None:
        settings = get_settings()
        # 统一开启 decode_responses=True，避免业务层在热点缓存、JWT 黑名单与限流计数中重复解码 bytes
        _redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


async def ping_redis() -> bool:
    """探测 Redis 服务可用性。

    返回值:
        bool: PING 响应正常时返回 True。
    异常:
        RedisError: 网络不可达或鉴权失败时向上抛出。
    """
    client = get_redis()
    return bool(await client.ping())


async def close_redis() -> None:
    """关闭异步 Redis 连接池并清空全局单例引用。

    副作用:
        释放底层连接池资源，防止应用优雅停机时连接泄漏。
    """
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


@asynccontextmanager
async def doc_distributed_lock(doc_id: int, ttl_seconds: int = 600) -> AsyncGenerator[None, None]:
    """按 doc_id 获取非阻塞 Redis 分布式锁（`tk:lock:doc:{doc_id}`）。

    遵循红线 3 / D1：确保同一文档的首次入库、版本替换与元数据同步串行执行，
    防止并发覆盖造成版本错乱或脏清理。

    参数:
        doc_id (int): 目标知识文档主键 ID。
        ttl_seconds (int): 锁自动过期时间（秒），默认 600 秒，防止 Worker 异常崩溃导致死锁。
    返回值:
        AsyncGenerator[None, None]: 持有锁期间的执行上下文。
    异常:
        BusinessError(ErrorCode.DOC_LOCKED): 锁已被其他任务持有时立即快速失败抛出。
    """
    client = get_redis()
    # 采用 blocking=False 快速失败而非阻塞等待，避免并发上传或重跑请求长时间占满 API/Worker 协程
    lock = client.lock(f"tk:lock:doc:{doc_id}", timeout=ttl_seconds, blocking=False)
    acquired = await lock.acquire(blocking=False)
    if not acquired:
        raise BusinessError(ErrorCode.DOC_LOCKED, "文档正在解析或版本替换中，请稍后重试")
    try:
        yield
    finally:
        # 容忍极端情况下任务耗时超过 ttl_seconds 导致锁已自动过期时的释放异常，不掩盖主流程结果
        try:
            await lock.release()
        except Exception:
            pass
