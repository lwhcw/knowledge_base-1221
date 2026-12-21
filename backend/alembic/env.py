"""Alembic 异步数据库迁移环境配置模块。

所属模块：Phase 0 公共基础（MySQL Schema 迁移基础设施）
核心职责：
    将 Alembic 迁移上下文绑定到 `app.models.Base.metadata` 与 `.env` 中的 `MYSQL_DSN`，
    支持离线生成 SQL 脚本与基于 SQLAlchemy 2.0 `aiomysql` 异步引擎的在线迁移执行。
核心对外导出：
    - get_url: 动态读取当前环境的 MySQL 连接串
    - run_migrations_offline: 离线模式输出迁移 DDL
    - do_run_migrations: 在同步回调中执行实际迁移事务
    - run_async_migrations / run_migrations_online: 在线异步迁移入口
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import get_settings
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 统一挂载聚合后的 ORM Base.metadata，确保 autogenerate 能扫描全部 8 张核心业务表
target_metadata = Base.metadata


def get_url() -> str:
    """从统一配置中心获取当前环境的 MySQL 异步 DSN。

    返回值:
        str: `settings.MYSQL_DSN` 连接字符串，避免在 `alembic.ini` 中硬编码明文密码。
    """
    return get_settings().MYSQL_DSN


def run_migrations_offline() -> None:
    """以离线模式运行迁移（仅生成 SQL，不建立真实数据库连接）。

    副作用:
        将带字面量绑定的 DDL 语句输出至标准输出或目标脚本。
    """
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在已建立的数据库连接上同步执行迁移事务。

    参数:
        connection (Connection): 由异步连接 `run_sync` 桥接传入的同步连接句柄。
    """
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """创建一次性异步引擎并执行在线数据库迁移。

    副作用:
        使用 `NullPool` 执行完迁移后立即销毁引擎，防止短生命周期 CLI 进程残留连接池。
    """
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = get_url()
    # 迁移为一次性 CLI 操作，禁用连接池（NullPool）避免脚本退出前连接未及时释放
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式迁移入口，通过 `asyncio.run` 驱动异步迁移流程。"""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
