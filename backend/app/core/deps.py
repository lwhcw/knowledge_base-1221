import uuid
from collections.abc import AsyncGenerator

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import RequestContext, build_c_context
from app.db.mysql import get_async_session


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async for session in get_async_session():
        yield session


async def get_c_context(
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> RequestContext:
    """C 端匿名上下文依赖（D2）：X-Session-Id 为匿名访客凭证 visitor_id，权限锁定 public。"""
    visitor_id = (x_session_id or "").strip() or f"vis_{uuid.uuid4().hex}"
    return build_c_context(visitor_id=visitor_id)


DbSessionDep = Depends(get_db)
