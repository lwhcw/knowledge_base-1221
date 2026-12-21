from loguru import logger
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

from app.core.config import get_settings

_mongo_client: AsyncIOMotorClient | None = None


def get_mongo_client() -> AsyncIOMotorClient:
    global _mongo_client
    if _mongo_client is None:
        settings = get_settings()
        _mongo_client = AsyncIOMotorClient(settings.MONGO_URI)
    return _mongo_client


def get_mongo_db() -> AsyncIOMotorDatabase:
    settings = get_settings()
    return get_mongo_client()[settings.MONGO_DB]


async def ensure_mongo_indexes() -> None:
    db = get_mongo_db()
    await db.chat_sessions.create_index([("session_id", ASCENDING)], unique=True, name="uk_session_id")
    await db.chat_sessions.create_index(
        [("client_type", ASCENDING), ("visitor_id", ASCENDING), ("updated_at", DESCENDING)],
        name="idx_client_visitor_updated",
    )
    await db.chat_sessions.create_index(
        [("client_type", ASCENDING), ("user_id", ASCENDING), ("updated_at", DESCENDING)],
        name="idx_client_user_updated",
    )
    await db.chat_messages.create_index([("message_id", ASCENDING)], unique=True, name="uk_message_id")
    await db.chat_messages.create_index(
        [("session_id", ASCENDING), ("created_at", ASCENDING)],
        name="idx_session_created",
    )
    await db.chat_messages.create_index(
        [("source_type", ASCENDING), ("created_at", DESCENDING)],
        name="idx_source_created",
    )
    logger.info("MongoDB indexes verified.")


async def ping_mongo() -> bool:
    client = get_mongo_client()
    await client.admin.command("ping")
    return True


def close_mongo() -> None:
    global _mongo_client
    if _mongo_client is not None:
        _mongo_client.close()
        _mongo_client = None
