"""五库一键幂等初始化脚本（python -m app.db.init_all）。"""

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
    """幂等写入初始管理员账号（仅当 sys_user 表中尚无该用户名时创建）。"""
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
    """初始化五库索引/Bucket/约束与种子账号（假设 MySQL 已通过 alembic upgrade head 建表）。"""
    await ensure_minio_buckets()
    await ensure_milvus_collection()
    await ensure_neo4j_constraints()
    await ensure_mongo_indexes()
    await seed_initial_admin()


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    try:
        await init_all_stores()
        logger.info("All 5 stores initialized successfully.")
    finally:
        await close_neo4j()
        await close_mysql()


if __name__ == "__main__":
    asyncio.run(main())
