"""FastAPI 公共路由依赖（Depends）模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 1 节与 AGENTS.md 红线 1 / D2）。
核心职责：
- 提供异步 MySQL `AsyncSession` 请求级依赖，确保会话按请求生命周期正确关闭。
- 提供 C 端匿名访客权限上下文依赖，从 `X-Session-Id` 提取或兜底生成 `visitor_id`，
  并将访问权限强制锁定为 `public`。
核心对外导出：
- `get_db()`、`get_c_context()`、`DbSessionDep`
"""

import uuid
from collections.abc import AsyncGenerator

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import RequestContext, build_c_context
from app.db.mysql import get_async_session


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """提供请求级 MySQL 异步数据库会话依赖。

    通过委托 `get_async_session()` 生成器，保证路由处理完毕或发生异常时会话自动关闭归还连接池。

    Yields:
        当前请求独享的 SQLAlchemy `AsyncSession` 实例。
    """
    async for session in get_async_session():
        yield session


async def get_c_context(
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> RequestContext:
    """构造 C 端匿名访客请求上下文（D2 / 红线 1）。

    仅读取 `X-Session-Id` 作为匿名访客标识 `visitor_id`（缺失时由服务端兜底生成），
    忽略任何前端可见性参数并由服务端强制锁定 `access_scope=("public",)`。

    Args:
        x_session_id: 请求头 `X-Session-Id` 传入的匿名访客凭证。

    Returns:
        `client_type="c_end"` 且 `access_scope=("public",)` 的不可变 `RequestContext`。
    """
    # 首次访问未携带 X-Session-Id 时生成临时访客 ID，避免空字符串导致不同匿名用户共享会话/限流桶
    visitor_id = (x_session_id or "").strip() or f"vis_{uuid.uuid4().hex}"
    return build_c_context(visitor_id=visitor_id)


# 快捷依赖别名，供业务路由统一声明数据库会话注入
DbSessionDep = Depends(get_db)
