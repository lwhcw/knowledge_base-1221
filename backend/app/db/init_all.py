"""五库一键幂等初始化与种子数据脚本（`python -m app.db.init_all`）。

所属模块：Phase 0 公共基础（基础设施初始化工具）
核心职责：
    在完成 MySQL Alembic 建表（`alembic upgrade head`）后，一次性幂等初始化
    MinIO 私有 Bucket、Milvus 2.5+ 中文 BM25 Collection、Neo4j 图谱约束/索引、
    MongoDB 会话/消息索引，并写入默认系统管理员种子账号。
核心对外导出：
    - seed_initial_admin: 幂等写入初始管理员账号
    - init_all_stores: 按序编排五库幂等初始化
    - main: CLI 异步入口，负责日志配置与退出时资源清理
"""

import asyncio

from loguru import logger
from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import hash_password
from app.core.trace import configure_logging
from app.db.milvus import ensure_milvus_collection
from app.db.minio import ensure_minio_buckets
from app.db.mongo import ensure_mongo_indexes
from app.db.mysql import close_mysql, get_session_factory
from app.db.neo4j import close_neo4j, ensure_neo4j_constraints
from app.models.user import SysUser


async def seed_initial_admin() -> None:
    """幂等写入初始 B 端管理员账号。

    仅当 `sys_user` 表中不存在 `INIT_ADMIN_USERNAME` 时创建，防止重复执行脚本覆盖
    生产环境已被修改的管理员密码或角色。

    副作用:
        在 MySQL `sys_user` 表中插入一条 `role='admin'`、`status=1` 的管理员记录。
    异常:
        SQLAlchemyError: MySQL 未建表或写入失败时向上抛出。
    """
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        existing = await session.scalar(
            select(SysUser).where(SysUser.username == settings.INIT_ADMIN_USERNAME)
        )
        if existing is not None:
            logger.info("Initial admin '{}' already exists.", settings.INIT_ADMIN_USERNAME)
            return
        admin = SysUser(
            username=settings.INIT_ADMIN_USERNAME,
            password_hash=hash_password(settings.INIT_ADMIN_PASSWORD),
            display_name="系统掌柜管理员",
            role="admin",
            status=1,
        )
        session.add(admin)
        await session.commit()
        logger.info("Seeded initial admin '{}'.", settings.INIT_ADMIN_USERNAME)


async def init_all_stores() -> None:
    """按依赖顺序幂等初始化五库结构与种子账号。

    前提约束:
        调用前需先通过 `alembic upgrade head` 完成 MySQL 8 张业务表的迁移。
    异常:
        RuntimeError / Exception: 任一存储初始化失败或 Milvus 描述契约不匹配时中断并抛出。
    """
    await ensure_minio_buckets()
    await ensure_milvus_collection()
    await ensure_neo4j_constraints()
    await ensure_mongo_indexes()
    await seed_initial_admin()


async def main() -> None:
    """脚本主入口：初始化日志、执行五库初始化并确保连接资源释放。

    副作用:
        无论成功或异常，退出前均会释放 Neo4j 与 MySQL 异步连接池，避免事件循环关闭警告。
    """
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    try:
        await init_all_stores()
        logger.info("All 5 stores initialized successfully.")
    finally:
        # 显式回收异步驱动连接池，防止 asyncio.run() 退出阶段抛出未关闭传输层异常
        await close_neo4j()
        await close_mysql()


if __name__ == "__main__":
    asyncio.run(main())
