import time
import uuid

from redis.asyncio import Redis

from app.core.exceptions import BusinessError, ErrorCode


async def check_sliding_window_rate_limit(
    redis: Redis,
    key: str,
    limit: int,
    window_seconds: int = 60,
) -> None:
    """基于 Redis ZSET 的滑动窗口限流（与 docs/specs/00 第 4.6 节一致）。"""
    now_ms = int(time.time() * 1000)
    window_start_ms = now_ms - window_seconds * 1000
    member = f"{now_ms}:{uuid.uuid4().hex[:6]}"

    pipe = redis.pipeline()
    pipe.zremrangebyscore(key, 0, window_start_ms)
    pipe.zcard(key)
    _, current_count = await pipe.execute()

    if current_count >= limit:
        raise BusinessError(ErrorCode.RATE_LIMITED, "请求过于频繁，请稍后再试")

    pipe = redis.pipeline()
    pipe.zadd(key, {member: now_ms})
    pipe.expire(key, window_seconds + 5)
    await pipe.execute()
