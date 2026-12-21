"""Phase 0 / M01 公共会话、双端鉴权、角色与访客限流依赖。"""

import re
from collections.abc import AsyncGenerator
from uuid import uuid4

from fastapi import Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from loguru import logger
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.core.rate_limit import check_sliding_window_rate_limit, get_client_ip
from app.core.security import (
    RequestContext,
    build_b_context,
    build_c_context,
    decode_access_token,
)
from app.core.trace import get_trace_id
from app.db.mysql import get_async_session
from app.db.redis import get_redis
from app.models.user import SysUser

_VISITOR_PATTERN = re.compile(r"[a-zA-Z0-9_-]{8,64}")
_bearer = Depends(HTTPBearer(auto_error=False))


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """注入请求级 MySQL 会话，退出时释放连接。"""
    async for session in get_async_session():
        yield session


DbSessionDep = Depends(get_db)


async def authenticate_b(
    db: AsyncSession, redis, authorization: str | None
) -> tuple[SysUser, dict]:
    """验证 Bearer JWT、Redis 黑名单和实时账号状态，返回账号与已验证的载荷。"""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise BusinessError(ErrorCode.UNAUTHORIZED, "请先登录")
    claims = decode_access_token(token.strip())
    try:
        # 黑名单不可用时无法确认凭证未撤销，拒绝访问。
        revoked = await redis.exists(f"tk:jwt:blacklist:{claims['jti']}")
    except RedisError:
        logger.error("JWT 黑名单查询失败")
        raise BusinessError(ErrorCode.UNAUTHORIZED, "无法验证登录凭证") from None
    if revoked:
        raise BusinessError(ErrorCode.UNAUTHORIZED, "登录凭证已失效")
    user = await db.get(SysUser, int(claims["sub"]))
    if user is None:
        raise BusinessError(ErrorCode.UNAUTHORIZED, "登录凭证无效")
    if user.status != 1:
        raise BusinessError(ErrorCode.USER_DISABLED, "账号已被禁用")
    return user, claims


async def get_b_context(
    request: Request,
    db: AsyncSession = DbSessionDep,
    credentials: HTTPAuthorizationCredentials | None = _bearer,
) -> RequestContext:
    """以当前数据库角色签发 B 端上下文，并保存登出所需的已验签载荷。"""
    authorization = f"{credentials.scheme} {credentials.credentials}" if credentials else None
    user, claims = await authenticate_b(db, get_redis(), authorization)
    request.state.jwt_claims = claims
    return build_b_context(user.id, user.username, user.role, claims["jti"]).model_copy(
        update={"ip": get_client_ip(request), "trace_id": get_trace_id()}
    )


_b_context = Depends(get_b_context)


def require_roles(*roles: str):
    """创建角色守卫，未获授权时返回 40302。"""

    async def require_role(ctx: RequestContext = _b_context) -> RequestContext:
        """使用已确认的数据库角色检查当前路由的访问权限。"""
        if ctx.role not in roles:
            raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "角色权限不足")
        return ctx

    return require_role


async def get_c_context(
    request: Request, response: Response, x_session_id: str | None = Header(default=None)
) -> RequestContext:
    """校验或签发访客凭证，仅给予公开资料访问范围。"""
    visitor_id = x_session_id or f"vis_{uuid4().hex}"
    if not _VISITOR_PATTERN.fullmatch(visitor_id):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, "X-Session-Id 格式非法")
    request.state.visitor_id = visitor_id
    response.headers["X-Session-Id"] = visitor_id
    return build_c_context(visitor_id).model_copy(
        update={"ip": get_client_ip(request), "trace_id": get_trace_id()}
    )


_c_context = Depends(get_c_context)


async def check_c_qa_rate_limit(ctx: RequestContext = _c_context) -> None:
    """按 IP 与访客凭证消费问答配额，超限返回 42901。"""
    await check_sliding_window_rate_limit(
        get_redis(), f"tk:rl:c:qa:{ctx.ip}:{ctx.visitor_id}", get_settings().RATE_LIMIT_C_QA_PER_MIN
    )


async def check_c_web_rate_limit(ctx: RequestContext = _c_context) -> None:
    """在触发 MCP 前消费联网配额，超限抛出 42901。"""
    await check_sliding_window_rate_limit(
        get_redis(),
        f"tk:rl:c:web:{ctx.ip}:{ctx.visitor_id}",
        get_settings().RATE_LIMIT_C_WEB_PER_MIN,
    )
