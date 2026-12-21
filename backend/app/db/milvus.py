"""Milvus 2.5+ 向量库客户端与 Collection 契约校验封装模块。

所属模块：Phase 0 公共基础（五库存储封装层）
核心职责：
    封装同步 `pymilvus.MilvusClient` 的单例管理与异步线程包装，实现
    `travel_kb_chunks` Collection 的幂等建表（含 1024 维稠密向量、Milvus 2.5+ 原生中文
    BM25 Function 与双端权限/有效期标量索引）及启动期描述契约强校验（红线 2）。
核心对外导出：
    - get_milvus_client: 获取同步 MilvusClient 单例
    - verify_collection_description: 校验既有 Collection 描述与 `.env` 配置一致性
    - ensure_milvus_collection_sync / ensure_milvus_collection: 幂等初始化或校验 Collection
    - ping_milvus: 异步探活 Milvus
    - close_milvus: 关闭客户端连接并重置单例
"""

import asyncio
from typing import Any

from loguru import logger
from pymilvus import DataType, Function, FunctionType, MilvusClient

from app.core.config import get_settings

_milvus_client: MilvusClient | None = None


def get_milvus_client() -> MilvusClient:
    """懒加载获取全局同步 MilvusClient 单例。

    返回值:
        MilvusClient: 连接到 `MILVUS_URI` 的客户端实例。
    副作用:
        首次调用时建立 gRPC/HTTP 连接并缓存至模块级 `_milvus_client`。
    """
    global _milvus_client
    if _milvus_client is None:
        settings = get_settings()
        kwargs: dict[str, Any] = {"uri": settings.MILVUS_URI}
        if settings.MILVUS_TOKEN:
            kwargs["token"] = settings.MILVUS_TOKEN
        _milvus_client = MilvusClient(**kwargs)
    return _milvus_client


def verify_collection_description(actual_desc: str, expected_desc: str) -> None:
    """校验 Milvus Collection 的元数据描述是否与当前环境配置严格一致。

    遵循红线 2：防止切换 Embedding 模型、版本、维度或中文 BM25 稀疏配置后，
    旧 Collection 继续混用导致向量空间错乱。

    参数:
        actual_desc (str): Milvus 服务端已有 Collection 的 `description` 字段。
        expected_desc (str): 由 `.env` 推导出的期望契约描述串。
    异常:
        RuntimeError: 两者不一致时立即阻断启动，强制运维排查或重建 Collection。
    """
    if actual_desc.strip() != expected_desc.strip():
        raise RuntimeError(
            f"Milvus Collection 元数据不匹配！期望: '{expected_desc}', 实际: '{actual_desc}'。"
            "请检查 EMBED_MODEL/EMBED_VERSION/EMBED_DIM 配置或重建 Collection。"
        )


def ensure_milvus_collection_sync() -> None:
    """同步幂等创建 `travel_kb_chunks` Collection 并校验元数据契约。

    若目标 Collection 已存在，仅校验 `description` 是否符合当前 `.env` 契约；
    若不存在，则按 `docs/specs/00` 第 4.2 节建表，绑定原生中文 BM25 Function 及全套
    向量/标量索引。

    异常:
        RuntimeError: 既有 Collection 描述与配置不匹配时抛出。
        MilvusException: 建表或建索引失败时抛出。
    """
    settings = get_settings()
    client = get_milvus_client()
    collection_name = settings.MILVUS_COLLECTION
    expected_desc = settings.expected_milvus_description

    if client.has_collection(collection_name):
        info = client.describe_collection(collection_name)
        actual_desc = info.get("description", "")
        # 已建表时强制比对 description 版本锁，防止模型切换后静默产生错误召回
        try:
            verify_collection_description(actual_desc, expected_desc)
        except RuntimeError:
            logger.critical("Milvus Embedding 元数据不匹配，请修正配置或重建索引")
            raise
        logger.info("Milvus collection '{}' verified: {}", collection_name, actual_desc)
        return

    # 关闭 dynamic_field 与 auto_id，强制所有入库字段严格受 Schema 契约约束
    schema = client.create_schema(
        auto_id=False,
        enable_dynamic_field=False,
        description=expected_desc,
    )
    schema.add_field("chunk_id", DataType.VARCHAR, max_length=64, is_primary=True)
    schema.add_field("dense_vector", DataType.FLOAT_VECTOR, dim=settings.EMBED_DIM)
    schema.add_field("sparse_vector", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field("doc_id", DataType.INT64)
    schema.add_field("version", DataType.INT32)
    schema.add_field("visibility", DataType.VARCHAR, max_length=16)
    schema.add_field("category", DataType.VARCHAR, max_length=16)
    schema.add_field("destination_path", DataType.VARCHAR, max_length=256)
    schema.add_field("valid_from_ts", DataType.INT64)
    schema.add_field("valid_to_ts", DataType.INT64)
    schema.add_field("is_enabled", DataType.BOOL)
    schema.add_field("doc_title", DataType.VARCHAR, max_length=256)
    schema.add_field("section_title", DataType.VARCHAR, max_length=512)
    # 启用中文分词器（type=chinese），为 Milvus 2.5+ 原生 BM25 全文稀疏检索提供语料分词
    schema.add_field(
        "content",
        DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    schema.add_field("image_keys", DataType.JSON)

    # Milvus 2.5+ 原生中文 BM25 Function：写入与 upsert 均省略 sparse_vector，由服务端基于 content 自动计算
    bm25_fn = Function(
        name="content_bm25",
        function_type=FunctionType.BM25,
        input_field_names=["content"],
        output_field_names=["sparse_vector"],
    )
    schema.add_function(bm25_fn)

    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="dense_vector",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )
    index_params.add_index(
        field_name="sparse_vector",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )
    # 为权限、启停、版本与类目等高频等值过滤字段建立倒排索引，保障红线 1 前置过滤性能
    for scalar_field in ("doc_id", "version", "visibility", "category", "destination_path", "is_enabled"):
        index_params.add_index(field_name=scalar_field, index_type="INVERTED")
    # 有效期时间戳用于区间范围过滤（valid_from_ts <= now <= valid_to_ts），选用 STL_SORT 索引
    for ts_field in ("valid_from_ts", "valid_to_ts"):
        index_params.add_index(field_name=ts_field, index_type="STL_SORT")

    client.create_collection(
        collection_name=collection_name,
        schema=schema,
        index_params=index_params,
    )
    logger.info("Milvus collection '{}' created with Chinese BM25: {}", collection_name, expected_desc)


async def ensure_milvus_collection() -> None:
    """异步包装 Collection 初始化与契约校验。

    副作用:
        通过 `asyncio.to_thread` 在工作线程执行同步 pymilvus 调用，避免阻塞 FastAPI 事件循环。
    """
    await asyncio.to_thread(ensure_milvus_collection_sync)


async def ping_milvus() -> bool:
    """异步探测 Milvus 服务可用性。

    返回值:
        bool: 成功列举 Collections 时返回 True。
    异常:
        MilvusException / Exception: 连通性异常时向上抛出。
    """
    def _ping() -> bool:
        client = get_milvus_client()
        client.list_collections()
        return True

    # pymilvus 客户端为同步阻塞 IO，统一丢入线程池防止健康检查卡死主事件循环
    return await asyncio.to_thread(_ping)


def close_milvus() -> None:
    """关闭 Milvus 客户端连接并清空全局单例。

    副作用:
        释放底层 gRPC 通道资源，供应用退出阶段调用。
    """
    global _milvus_client
    if _milvus_client is not None:
        _milvus_client.close()
        _milvus_client = None
