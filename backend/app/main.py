"""FastAPI 应用入口、生命周期管理与五库健康探活模块。

所属模块：Phase 0 公共基础（Web 应用入口层）
核心职责：
    构建 FastAPI 应用实例，装配全链路追踪中间件（`TraceIdMiddleware`）、CORS 与全局
    异常处理器；在应用启动阶段校验并初始化五库元数据契约（测试环境除外），停机阶段
    统一回收全部存储连接；对外提供五库 + Redis 并行探活端点 `/health`。
核心对外导出：
    - lifespan: FastAPI 异步生命周期上下文管理器
    - create_app: FastAPI 应用工厂函数（便于测试与多实例隔离）
    - app: 默认 ASGI 应用实例
"""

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
    """执行单个存储依赖的带超时探活并收敛异常结果。

    参数:
        name (str): 存储组件名称（如 `mysql`、`milvus`）。
        coro: 返回 bool 的异步探活协程对象。
    返回值:
        tuple[str, dict[str, Any]]: `(组件名, {"status": "ok"|"error", ...})` 二元组。
    """
    try:
        # 单路探活强制 3 秒超时，防止某一存储挂起拖垮整个 /health 响应导致容器误杀或探针堆积
        await asyncio.wait_for(coro, timeout=3.0)
        return name, {"status": "ok"}
    except Exception as exc:
        logger.warning("Health probe '{}' failed: {}", name, exc)
        return name, {"status": "error", "detail": str(exc)}


@asynccontextmanager
async def lifespan(_: FastAPI):
    """管理 FastAPI 应用启动初始化与停机资源回收的生命周期。

    启动阶段：配置结构化日志，并在非测试环境下幂等初始化 MinIO/Milvus/Neo4j/MongoDB
    结构及校验 Milvus Collection 元数据锁（红线 2）。
    停机阶段：按序关闭 Redis、Neo4j、MySQL、MongoDB 与 Milvus 连接，避免句柄泄漏。
    """
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    logger.info("Starting Travel-KB API (env={})...", settings.APP_ENV)
    # 单元测试环境（APP_ENV=test）无外部五库容器，跳过启动期真实连接校验以保证离线单测可独立运行
    if settings.APP_ENV != "test":
        # 启动期初始化并校验五库元数据（Milvus 2.5 中文 BM25 + Embedding 版本锁）
        await ensure_minio_buckets()
        await ensure_milvus_collection()
        await ensure_neo4j_constraints()
        await ensure_mongo_indexes()
    try:
        yield
    finally:
        # 无论进程正常退出还是启动失败回滚，均统一释放全部客户端连接池
        await close_redis()
        await close_neo4j()
        await close_mysql()
        close_mongo()
        close_milvus()
        logger.info("Travel-KB API shutdown complete.")


def create_app() -> FastAPI:
    """构建并装配 FastAPI 应用实例。

    返回值:
        FastAPI: 已注册中间件、异常处理器、v1 路由与 `/health` 端点的应用对象。
    """
    app = FastAPI(
        title="旅游掌柜智库（RAG）API",
        version="0.1.0",
        lifespan=lifespan,
    )

    # 先注册 TraceIdMiddleware，确保后续异常处理与业务日志均能读取同一请求的 trace_id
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
        """五库 + Redis 并行探活接口（Phase 0 验收核心端点）。

        返回值:
            JSONResponse: 全部依赖正常时返回 HTTP 200（`code=0`），任一异常时返回 HTTP 503
            （`code=50001`）并附带各组件明细状态。
        """
        # 使用 asyncio.gather 并行探活 6 个依赖，最坏耗时收敛在单次 3 秒超时内而非串行累加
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
