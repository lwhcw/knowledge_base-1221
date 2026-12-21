"""MySQL 异步引擎与会话工厂封装模块。

所属模块：Phase 0 公共基础（五库存储封装层）
核心职责：
    基于 SQLAlchemy 2.0 异步模式与 aiomysql 驱动，管理全局复用的 AsyncEngine 与
    AsyncSession 工厂，并提供探活与连接池销毁能力。
核心对外导出：
    - get_mysql_engine: 懒加载获取全局 AsyncEngine 单例
    - get_session_factory: 获取全局 async_sessionmaker 会话工厂
    - get_async_session: FastAPI 依赖注入用的异步会话生成器
    - ping_mysql: MySQL 连通性探活（供 /health 使用）
    - close_mysql: 关闭并清理连接池（供应用退出与脚本收尾使用）
"""

from collections.abc import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_mysql_engine() -> AsyncEngine:
    """懒加载获取全局 MySQL 异步引擎并初始化会话工厂。

    返回值:
        AsyncEngine: 绑定当前配置的 SQLAlchemy 异步引擎单例。
    副作用:
        首次调用时创建连接池并初始化模块级 `_engine` 与 `_session_factory`。
    """
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        # 开启 pool_pre_ping 以自动剔除 MySQL 服务端超时断开的僵尸连接，避免长驻服务偶发断连报错
        _engine = create_async_engine(
            settings.MYSQL_DSN,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            echo=False,
        )
        # 禁用 expire_on_commit，防止异步上下文中 commit 后访问 ORM 属性触发隐式同步 IO 报错
        _session_factory = async_sessionmaker(
            bind=_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """获取全局异步会话工厂。

    返回值:
        async_sessionmaker[AsyncSession]: 可创建 AsyncSession 的会话工厂。
    """
    if _session_factory is None:
        get_mysql_engine()
    assert _session_factory is not None
    return _session_factory


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """生成单次请求生命周期内的 MySQL 异步会话（供 FastAPI Depends 注入）。

    返回值:
        AsyncGenerator[AsyncSession, None]: 异步上下文托管的数据库会话，退出时自动关闭归还连接。
    """
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def ping_mysql() -> bool:
    """执行轻量级 SQL 探测 MySQL 服务可用性。

    返回值:
        bool: 执行 `SELECT 1` 成功时返回 True。
    异常:
        SQLAlchemyError / OSError: 连接失败或认证异常时向上抛出，由健康检查统一捕获。
    """
    engine = get_mysql_engine()
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return True


async def close_mysql() -> None:
    """优雅销毁 MySQL 连接池并重置全局单例。

    副作用:
        释放所有活跃与空闲数据库连接，清空 `_engine` 和 `_session_factory` 引用。
    """
    global _engine, _session_factory
    if _engine is not None:
        # 显式 dispose 连接池，确保应用关闭或 CLI 脚本退出时不残留未关闭的协程连接
        await _engine.dispose()
        _engine = None
        _session_factory = None
