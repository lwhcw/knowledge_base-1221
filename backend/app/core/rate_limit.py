"""Redis 滑动窗口限流工具模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 4.6 节 Redis Key 与限流规范）。
核心职责：
- 基于 Redis ZSET 实现毫秒级滑动窗口限流，避免固定窗口临界突发流量穿透，
  主要服务于 C 端匿名问答与联网搜索接口的频控保护。
核心对外导出：
- `check_sliding_window_rate_limit()`
"""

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
    """基于 Redis ZSET 执行滑动窗口限流校验。

    采用「先清理过期记录并计数，超限即拒绝，未超限再写入本次请求」的两阶段 Pipeline，
    保证被拦截的请求不会挤占后续合法窗口配额。

    Args:
        redis: 异步 Redis 客户端实例。
        key: 限流维度 Key（如 `tk:rl:c_qa:{visitor_id}`）。
        limit: 单个时间窗口内允许的最大请求次数。
        window_seconds: 滑动时间窗口长度（秒），默认 60 秒。

    Raises:
        BusinessError(ErrorCode.RATE_LIMITED): 当前窗口内请求数已达到或超过 `limit`。
    """
    now_ms = int(time.time() * 1000)
    window_start_ms = now_ms - window_seconds * 1000
    # 拼接随机后缀防止同一毫秒内的并发请求在 ZSET 中发生 member 覆盖导致漏计
    member = f"{now_ms}:{uuid.uuid4().hex[:6]}"

    # 第一阶段：通过 Pipeline 批量剔除窗口外历史时间戳并统计当前有效请求数，减少网络 RTT
    pipe = redis.pipeline()
    pipe.zremrangebyscore(key, 0, window_start_ms)
    pipe.zcard(key)
    _, current_count = await pipe.execute()

    if current_count >= limit:
        raise BusinessError(ErrorCode.RATE_LIMITED, "请求过于频繁，请稍后再试")

    # 第二阶段：仅在放行后写入本次请求，并额外延长 5 秒过期时间防止冷 Key 永久滞留内存
    pipe = redis.pipeline()
    pipe.zadd(key, {member: now_ms})
    pipe.expire(key, window_seconds + 5)
    await pipe.execute()
