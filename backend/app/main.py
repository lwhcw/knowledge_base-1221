import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.api.v1.router import api_v1_router
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.response import fail, ok
from app.core.trace import TraceIdMiddleware, configure_logging
from app.db.milvus import close_milvus, ensure_milvus_collection, ping_milvus
from app.db.minio import ensure_minio_buckets, ping_minio
from app.db.mongo import close_mongo, ensure_mongo_indexes, ping_mongo
from app.db.mysql import close_mysql, ping_mysql
from app.db.neo4j import close_neo4j, ensure_neo4j_constraints, ping_neo4j
from app.db.redis import close_redis, ping_redis


async def _probe(name: str, coro) -> tuple[str, dict[str, Any]]:
    try:
        await asyncio.wait_for(coro, timeout=3.0)
        return name, {"status": "ok"}
    except Exception as exc:
        logger.warning("Health probe '{}' failed: {}", name, exc)
        return name, {"status": "error", "detail": str(exc)}


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    logger.info("Starting Travel-KB API (env={})...", settings.APP_ENV)
    if settings.APP_ENV != "test":
        # 启动期初始化并校验五库元数据（Milvus 2.5 中文 BM25 + Embedding 版本锁）
        await ensure_minio_buckets()
        await ensure_milvus_collection()
        await ensure_neo4j_constraints()
        await ensure_mongo_indexes()
    try:
        yield
    finally:
        await close_redis()
        await close_neo4j()
        await close_mysql()
        close_mongo()
        close_milvus()
        logger.info("Travel-KB API shutdown complete.")


def create_app() -> FastAPI:
    app = FastAPI(
        title="旅游掌柜智库（RAG）API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(TraceIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_exception_handlers(app)
    app.include_router(api_v1_router)

    @app.get("/health", tags=["Health"])
    async def health_check() -> JSONResponse:
        """五库 + Redis 并行探活接口（Phase 0 验收核心端点）。"""
        checks = await asyncio.gather(
            _probe("mysql", ping_mysql()),
            _probe("redis", ping_redis()),
            _probe("milvus", ping_milvus()),
            _probe("neo4j", ping_neo4j()),
            _probe("mongodb", ping_mongo()),
            _probe("minio", ping_minio()),
        )
        details = dict(checks)
        all_ok = all(v["status"] == "ok" for v in details.values())
        if all_ok:
            return JSONResponse(status_code=200, content=ok({"status": "healthy", "stores": details}))
        return JSONResponse(
            status_code=503,
            content=fail(50001, "部分存储依赖不可用", {"status": "degraded", "stores": details}),
        )

    return app


app = create_app()
