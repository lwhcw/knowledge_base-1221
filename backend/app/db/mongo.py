"""MongoDB 7.x 异步客户端与会话/消息索引初始化封装模块。

所属模块：Phase 0 公共基础（五库存储封装层）
核心职责：
    基于 Motor 管理全局异步 MongoDB 客户端与业务库句柄，幂等创建 `chat_sessions`
    与 `chat_messages` 集合的唯一索引及双端归属查询复合索引，并提供探活与连接关闭能力。
核心对外导出：
    - get_mongo_client: 懒加载获取全局 AsyncIOMotorClient 单例
    - get_mongo_db: 获取当前配置的业务数据库对象
    - ensure_mongo_indexes: 幂等创建会话与消息集合索引
    - ping_mongo: MongoDB 连通性探活
    - close_mongo: 关闭客户端并重置全局引用
"""

from loguru import logger
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

from app.core.config import get_settings

_mongo_client: AsyncIOMotorClient | None = None


def get_mongo_client() -> AsyncIOMotorClient:
    """懒加载获取全局 Motor 异步客户端单例。

    返回值:
        AsyncIOMotorClient: 连接到 `MONGO_URI` 的异步客户端。
    副作用:
        首次调用时初始化模块级 `_mongo_client`。
    """
    global _mongo_client
    if _mongo_client is None:
        settings = get_settings()
        _mongo_client = AsyncIOMotorClient(settings.MONGO_URI)
    return _mongo_client


def get_mongo_db() -> AsyncIOMotorDatabase:
    """获取当前项目对应的 MongoDB 业务数据库实例。

    返回值:
        AsyncIOMotorDatabase: 指向 `MONGO_DB` 的异步数据库句柄。
    """
    settings = get_settings()
    return get_mongo_client()[settings.MONGO_DB]


async def ensure_mongo_indexes() -> None:
    """幂等创建 `chat_sessions` 与 `chat_messages` 集合的核心索引。

    按 `docs/specs/00` 第 4.4 节建索引，支撑 C 端按 `visitor_id` 归属隔离（红线 1 / D2）、
    B 端按 `user_id` 查询会话列表，以及 M06 会话消息时序拉取与 M08 来源统计。

    异常:
        PyMongoError: 索引冲突或连接异常时向上抛出。
    """
    db = get_mongo_db()
    await db.chat_sessions.create_index([("session_id", ASCENDING)], unique=True, name="uk_session_id")
    # C 端按 (client_type, visitor_id) 隔离归属并按更新时间倒序分页（红线 1 / D2）
    await db.chat_sessions.create_index(
        [("client_type", ASCENDING), ("visitor_id", ASCENDING), ("updated_at", DESCENDING)],
        name="idx_client_visitor_updated",
    )
    # B 端按 (client_type, user_id) 隔离归属并按更新时间倒序分页
    await db.chat_sessions.create_index(
        [("client_type", ASCENDING), ("user_id", ASCENDING), ("updated_at", DESCENDING)],
        name="idx_client_user_updated",
    )
    await db.chat_messages.create_index([("message_id", ASCENDING)], unique=True, name="uk_message_id")
    # 支撑单会话消息按时间正序回放及多轮上下文窗口裁剪
    await db.chat_messages.create_index(
        [("session_id", ASCENDING), ("created_at", ASCENDING)],
        name="idx_session_created",
    )
    # 支撑 B 端看板按回答来源（kb / web / none）与时间范围聚合分析
    await db.chat_messages.create_index(
        [("source_type", ASCENDING), ("created_at", DESCENDING)],
        name="idx_source_created",
    )
    logger.info("MongoDB indexes verified.")


async def ping_mongo() -> bool:
    """通过 `admin.command("ping")` 探测 MongoDB 可用性。

    返回值:
        bool: 探测成功时返回 True。
    异常:
        PyMongoError: 网络异常或鉴权失败时向上抛出。
    """
    client = get_mongo_client()
    await client.admin.command("ping")
    return True


def close_mongo() -> None:
    """关闭 Motor 客户端连接并清空全局单例引用。

    副作用:
        释放底层连接池资源，供应用退出阶段调用。
    """
    global _mongo_client
    if _mongo_client is not None:
        _mongo_client.close()
        _mongo_client = None
