"""M01 访客限流，导出原子滑动窗口与可信代理传入的客户端 IP 解析。"""

from ipaddress import ip_address
from uuid import uuid4

from fastapi import Request
from loguru import logger
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.exceptions import BusinessError, ErrorCode

# 计数和占用配额在同一个 Redis 脚本内完成，所有实例采用 Redis 时钟。
_CONSUME = """
local stamp = redis.call('TIME')
local now = stamp[1] * 1000 + math.floor(stamp[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - ARGV[2] * 1000)
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[1]) then return {0, 0} end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return {1, ARGV[1] - count - 1}
"""


class SlidingWindowRateLimiter:
    """封装指定 Redis 客户端的原子式限流。"""

    def __init__(self, redis: Redis):
        """绑定当前 Redis 客户端用于消费配额。"""
        self.redis = redis

    async def check_and_consume(
        self, key: str, limit: int, window_seconds: int = 60
    ) -> tuple[bool, int]:
        """返回是否放行及剩余额度，Redis 故障时按 M01 要求放行。"""
        try:
            allowed, remaining = await self.redis.eval(
                _CONSUME, 1, key, limit, window_seconds, uuid4().hex
            )
        except RedisError:
            logger.error("访客限流 Redis 不可用，按降级策略放行")
            return True, limit
        return bool(allowed), int(remaining)


async def check_sliding_window_rate_limit(
    redis: Redis, key: str, limit: int, window_seconds: int = 60
) -> None:
    """消费指定限流桶的配额，超限抛出 42901。"""
    allowed, _ = await SlidingWindowRateLimiter(redis).check_and_consume(key, limit, window_seconds)
    if not allowed:
        raise BusinessError(ErrorCode.RATE_LIMITED, "请求过于频繁，请稍后再试")


def get_client_ip(request: Request) -> str:
    """读取网关清洗后的 IP 请求头，缺失时使用直接连接地址。"""
    candidates = [
        *request.headers.get("X-Forwarded-For", "").split(","),
        request.headers.get("X-Real-IP", ""),
        request.client.host if request.client else "",
    ]
    for candidate in candidates:
        try:
            return str(ip_address(candidate.strip()))
        except ValueError:
            continue
    return "unknown"
