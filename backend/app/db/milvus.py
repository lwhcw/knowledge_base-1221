import asyncio
from typing import Any

from loguru import logger
from pymilvus import DataType, Function, FunctionType, MilvusClient

from app.core.config import get_settings

_milvus_client: MilvusClient | None = None


def get_milvus_client() -> MilvusClient:
    global _milvus_client
    if _milvus_client is None:
        settings = get_settings()
        kwargs: dict[str, Any] = {"uri": settings.MILVUS_URI}
        if settings.MILVUS_TOKEN:
            kwargs["token"] = settings.MILVUS_TOKEN
        _milvus_client = MilvusClient(**kwargs)
    return _milvus_client


def verify_collection_description(actual_desc: str, expected_desc: str) -> None:
    """红线 2：启动期强校验 Milvus Collection 描述与 .env 一致，防向量空间错乱。"""
    if actual_desc.strip() != expected_desc.strip():
        raise RuntimeError(
            f"Milvus Collection 元数据不匹配！期望: '{expected_desc}', 实际: '{actual_desc}'。"
            "请检查 EMBED_MODEL/EMBED_VERSION/EMBED_DIM 配置或重建 Collection。"
        )


def ensure_milvus_collection_sync() -> None:
    """幂等创建 Milvus 2.5+ travel_kb_chunks（含原生中文 BM25 Function）并校验元数据。"""
    settings = get_settings()
    client = get_milvus_client()
    collection_name = settings.MILVUS_COLLECTION
    expected_desc = settings.expected_milvus_description

    if client.has_collection(collection_name):
        info = client.describe_collection(collection_name)
        actual_desc = info.get("description", "")
        verify_collection_description(actual_desc, expected_desc)
        logger.info("Milvus collection '{}' verified: {}", collection_name, actual_desc)
        return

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
    schema.add_field(
        "content",
        DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    schema.add_field("image_keys", DataType.JSON)

    # Milvus 2.5+ 原生中文 BM25 Function：写入/upsert 均省略 sparse_vector，由 Milvus 自动计算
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
    for scalar_field in ("doc_id", "version", "visibility", "category", "destination_path", "is_enabled"):
        index_params.add_index(field_name=scalar_field, index_type="INVERTED")
    for ts_field in ("valid_from_ts", "valid_to_ts"):
        index_params.add_index(field_name=ts_field, index_type="STL_SORT")

    client.create_collection(
        collection_name=collection_name,
        schema=schema,
        index_params=index_params,
    )
    logger.info("Milvus collection '{}' created with Chinese BM25: {}", collection_name, expected_desc)


async def ensure_milvus_collection() -> None:
    await asyncio.to_thread(ensure_milvus_collection_sync)


async def ping_milvus() -> bool:
    def _ping() -> bool:
        client = get_milvus_client()
        client.list_collections()
        return True

    return await asyncio.to_thread(_ping)


def close_milvus() -> None:
    global _milvus_client
    if _milvus_client is not None:
        _milvus_client.close()
        _milvus_client = None
