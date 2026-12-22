"""M09 稠密向量实现，导出 OpenAICompatEmbeddingModel 与 Milvus 元数据锁校验。"""

import asyncio
import math
from pathlib import Path
from threading import Lock
from time import perf_counter

import httpx
from loguru import logger

from app.db.milvus import verify_collection_description
from app.providers.base import EmbeddingModel, UpstreamModelError


def verify_milvus_embedding_metadata(milvus_client, settings) -> None:
    """验证已有 Collection 描述，向量空间不匹配时阻止启动。"""
    info = milvus_client.describe_collection(settings.MILVUS_COLLECTION)
    try:
        verify_collection_description(
            info.get("description", ""), settings.expected_milvus_description
        )
    except RuntimeError:
        logger.critical("Milvus Embedding 元数据不匹配，请修正配置或重建索引")
        raise


class OpenAICompatEmbeddingModel(EmbeddingModel):
    """通过标准 OpenAI Embeddings JSON 协议获取稠密向量。"""

    def __init__(self, client: httpx.AsyncClient, settings):
        self.client, self.settings = client, settings
        self._concurrency = asyncio.Semaphore(4)

    async def _request(self, texts, timeout, delays):
        """调用一批向量，核验响应顺序、维度与数值有限性。"""
        start = perf_counter()
        status = "error"
        usage = None
        settings = self.settings
        try:
            for delay in (*delays, None):
                try:
                    async with self._concurrency:
                        response = await self.client.post(
                            f"{settings.EMBED_BASE_URL.rstrip('/')}/embeddings",
                            headers={"Authorization": f"Bearer {settings.EMBED_API_KEY}"},
                            json={
                                "model": settings.EMBED_MODEL,
                                "input": [text[:6000] for text in texts],
                            },
                            timeout=timeout,
                        )
                        response.raise_for_status()
                    break
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    if (
                        delay is None
                        or isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code not in {429, 500, 502, 503, 504}
                    ):
                        raise
                    await asyncio.sleep(delay)
            payload = response.json()
            rows = sorted(payload["data"], key=lambda item: item["index"])
            if [row["index"] for row in rows] != list(range(len(texts))):
                raise ValueError("向量响应下标不匹配")
            vectors = [row["embedding"] for row in rows]
            if any(
                len(vector) != settings.EMBED_DIM
                or not all(type(value) in (int, float) and math.isfinite(value) for value in vector)
                for vector in vectors
            ):
                raise ValueError("向量维度或数值不合法")
            usage = (payload.get("usage") or {}).get("total_tokens")
            status = "ok"
            return [[float(value) for value in vector] for vector in vectors]
        except (httpx.HTTPError, KeyError, OverflowError, TypeError, ValueError):
            raise UpstreamModelError() from None
        finally:
            logger.bind(
                provider=settings.EMBED_PROVIDER,
                model=settings.EMBED_MODEL,
                latency_ms=int((perf_counter() - start) * 1000),
                status=status,
                token_usage=usage,
            ).info("Embedding 调用")

    async def aembed_texts(self, texts: list[str]) -> list[list[float]]:
        """按每批 32 条生成离线文档向量，最多同时发起 4 批。"""
        tasks = [
            asyncio.create_task(
                self._request(
                    texts[index : index + 32], self.settings.EMBED_BATCH_TIMEOUT_SECONDS, (1, 2, 4)
                )
            )
            for index in range(0, len(texts), 32)
        ]
        try:
            batches = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [vector for batch in batches for vector in batch]

    async def aembed_query(self, text: str) -> list[float]:
        """获取一条查询向量，采用在线超时与重试策略。"""
        vectors = await self._request([text], self.settings.EMBED_QUERY_TIMEOUT_SECONDS, (0.3,))
        return vectors[0]

    async def health_check(self) -> bool:
        """通过最小输入验证在线端点和向量维度。"""
        try:
            await self.aembed_query("ping")
        except UpstreamModelError:
            return False
        return True


class LocalInProcessEmbeddingModel(EmbeddingModel):
    """本机进程内离线加载 BGE-M3 权重的稠密向量适配器（免单独启动 8001 HTTP 服务）。

    采用懒加载单例 + `threading.Lock` + `asyncio.to_thread`，不阻塞 FastAPI 事件循环；
    仅输出 L2 归一化后的 1024 维稠密向量，严格遵守 Milvus 2.5+ 原生中文 BM25 契约（红线 2）。
    """

    def __init__(self, settings):
        self.settings = settings
        self._model = None
        self._load_lock = Lock()
        self._encode_lock = Lock()

    def _ensure_model(self):
        """线程安全地从本地磁盘离线懒加载 SentenceTransformer 模型。"""
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            model_dir = Path(self.settings.EMBED_LOCAL_MODEL_PATH or "")
            if not model_dir.is_dir():
                raise ValueError(f"本地向量模型目录不存在: {model_dir}")
            import torch
            from sentence_transformers import SentenceTransformer

            device = self.settings.EMBED_LOCAL_DEVICE
            if device == "auto":
                device = "cuda" if torch.cuda.is_available() else "cpu"
            logger.info("正在进程内加载本地 BGE-M3 模型: {} (device={})", model_dir, device)
            self._model = SentenceTransformer(
                str(model_dir.resolve()),
                device=device,
                local_files_only=True,
                trust_remote_code=False,
                model_kwargs={"torch_dtype": torch.float16} if device == "cuda" else {},
            )
            return self._model

    def _encode_sync(self, texts: list[str]) -> list[list[float]]:
        """在独立线程中执行同步编码与维度/数值校验。"""
        model = self._ensure_model()
        truncated = [text[:6000] for text in texts]
        with self._encode_lock:
            raw = model.encode(
                truncated,
                normalize_embeddings=True,
                show_progress_bar=False,
                batch_size=32,
            )
        vectors = [[float(v) for v in row] for row in raw.tolist()]
        if any(
            len(vec) != self.settings.EMBED_DIM
            or not all(math.isfinite(val) for val in vec)
            for vec in vectors
        ):
            raise ValueError("本地向量维度或数值不合法")
        return vectors

    async def _run_encode(self, texts: list[str]) -> list[list[float]]:
        """异步调度本地编码并记录结构化耗时日志。"""
        start = perf_counter()
        status = "error"
        try:
            vectors = await asyncio.to_thread(self._encode_sync, texts)
            status = "ok"
            return vectors
        except Exception as exc:
            logger.warning("进程内 BGE-M3 编码失败: {}: {}", type(exc).__name__, str(exc)[:200])
            raise UpstreamModelError() from None
        finally:
            logger.bind(
                provider="local_inprocess",
                model=self.settings.EMBED_MODEL,
                latency_ms=int((perf_counter() - start) * 1000),
                status=status,
                token_usage=None,
            ).info("Embedding 调用")

    async def aembed_texts(self, texts: list[str]) -> list[list[float]]:
        """批量生成离线文档切片稠密向量。"""
        if not texts:
            return []
        return await self._run_encode(texts)

    async def aembed_query(self, text: str) -> list[float]:
        """生成单条查询稠密向量。"""
        vectors = await self._run_encode([text])
        return vectors[0]

    async def health_check(self) -> bool:
        """校验本地模型目录存在且可正常输出期望维度向量。"""
        try:
            await self.aembed_query("ping")
            return True
        except UpstreamModelError:
            return False
