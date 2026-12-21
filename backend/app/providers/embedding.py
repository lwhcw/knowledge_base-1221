"""M09 稠密向量实现，导出 OpenAICompatEmbeddingModel 与 Milvus 元数据锁校验。"""

import asyncio
import math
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
