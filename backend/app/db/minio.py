"""MinIO 对象存储客户端与私有 Bucket 初始化封装模块。

所属模块：Phase 0 公共基础（五库存储封装层）
核心职责：
    管理同步 `minio.Minio` 客户端单例与异步线程包装，幂等创建三类业务私有 Bucket
    （原始文档 `kb-raw-files`、标准 Markdown `kb-parsed-md`、抽取图片 `kb-images`），
    确保所有 Bucket 均保持 Private（红线 1 / D4），并提供健康检查探活能力。
核心对外导出：
    - get_minio_client: 懒加载获取同步 Minio 客户端单例
    - ensure_minio_buckets_sync / ensure_minio_buckets: 幂等创建业务私有 Bucket
    - ping_minio: 异步探活 MinIO
"""

import asyncio

from loguru import logger
from minio import Minio

from app.core.config import get_settings

_minio_client: Minio | None = None


def get_minio_client() -> Minio:
    """懒加载获取全局同步 MinIO 客户端单例。

    返回值:
        Minio: 依据 `MINIO_*` 配置构造的对象存储客户端。
    副作用:
        首次调用时初始化模块级 `_minio_client`。
    """
    global _minio_client
    if _minio_client is None:
        settings = get_settings()
        _minio_client = Minio(
            endpoint=settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            secure=settings.MINIO_SECURE,
        )
    return _minio_client


def ensure_minio_buckets_sync() -> None:
    """同步幂等创建三个业务私有 Bucket。

    遵循红线 1 / D4：新创建的 Bucket 默认保持 Private 策略，严禁开启匿名公读，
    所有图片访问必须统一经由后端鉴权代理接口（M07）下发。

    异常:
        S3Error / Exception: MinIO 服务不可用或权限不足时向上抛出。
    """
    settings = get_settings()
    client = get_minio_client()
    # 业务三桶与 Milvus 内部桶共用同一 MinIO 实例，通过独立 Bucket 名实现物理隔离
    for bucket in (
        settings.MINIO_BUCKET_RAW,
        settings.MINIO_BUCKET_MD,
        settings.MINIO_BUCKET_IMAGES,
    ):
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
            logger.info("Created private MinIO bucket '{}'.", bucket)


async def ensure_minio_buckets() -> None:
    """异步包装业务私有 Bucket 幂等初始化。

    副作用:
        通过 `asyncio.to_thread` 将同步 MinIO SDK 调用卸载至线程池，避免阻塞事件循环。
    """
    await asyncio.to_thread(ensure_minio_buckets_sync)


async def ping_minio() -> bool:
    """异步探测 MinIO 服务可用性。

    返回值:
        bool: 成功执行 `list_buckets()` 时返回 True。
    异常:
        S3Error / Exception: 连通性失败或凭证错误时向上抛出。
    """
    def _ping() -> bool:
        client = get_minio_client()
        client.list_buckets()
        return True

    # minio 官方 SDK 为同步 urllib3 网络调用，需放进工作线程避免阻塞 FastAPI 主事件循环
    return await asyncio.to_thread(_ping)
