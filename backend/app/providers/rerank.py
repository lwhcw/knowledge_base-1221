"""M09 精排实现，导出 DashScope、本地协议及分批保护适配器。"""

import asyncio
import math
from time import perf_counter

import httpx
from loguru import logger

from app.providers.base import RerankModel, RerankResult, RerankUnavailableError


class _HttpRerank(RerankModel):
    """共享 HTTP 客户端、重试与响应校验。"""

    def __init__(self, client: httpx.AsyncClient, settings):
        self.client, self.settings = client, settings

    async def _send(self, payload: dict, output_key: str | None, size: int) -> list[RerankResult]:
        """发送协议请求，验证候选下标和分数并映射上游异常。"""
        start = perf_counter()
        status = "error"
        settings = self.settings
        try:
            for attempt in range(2):
                try:
                    response = await self.client.post(
                        settings.RERANK_BASE_URL,
                        json=payload,
                        headers={"Authorization": f"Bearer {settings.RERANK_API_KEY}"}
                        if settings.RERANK_API_KEY
                        else {},
                        timeout=settings.RERANK_TIMEOUT_SECONDS,
                    )
                    response.raise_for_status()
                    break
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    if (
                        attempt
                        or isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code < 500
                    ):
                        raise
                    await asyncio.sleep(0.5)
            result = response.json()
            if output_key:
                result = result[output_key]
            rows = []
            seen = set()
            for item in result["results"]:
                index, score = item["index"], item.get("relevance_score", item.get("score"))
                if (
                    type(index) is not int
                    or not 0 <= index < size
                    or index in seen
                    or not math.isfinite(score)
                ):
                    raise ValueError("非法精排结果")
                seen.add(index)
                rows.append(RerankResult(index, float(score)))
            status = "ok"
            return rows
        except (httpx.HTTPError, KeyError, OverflowError, TypeError, ValueError):
            raise RerankUnavailableError("精排服务暂不可用") from None
        finally:
            logger.bind(
                provider=settings.RERANK_PROVIDER,
                model=settings.RERANK_MODEL,
                latency_ms=int((perf_counter() - start) * 1000),
                status=status,
                token_usage=None,
            ).info("精排调用")

    async def health_check(self) -> bool:
        """用单个候选文档验证模型服务可用。"""
        try:
            return bool(await self.arerank("ping", ["ping"], top_n=1))
        except RerankUnavailableError:
            return False


class DashScopeRerankProvider(_HttpRerank):
    """适配百炼 input/parameters 与 output.results 协议。"""

    async def arerank(self, query, documents, *, top_n=5):
        """返回百炼精排的候选相对下标与原始分数。"""
        return await self._send(
            {
                "model": self.settings.RERANK_MODEL,
                "input": {"query": query, "documents": documents},
                "parameters": {"top_n": top_n, "return_documents": False},
            },
            "output",
            len(documents),
        )


class LocalCompatRerankProvider(_HttpRerank):
    """适配本地 Cohere/Jina 兼容的 /v1/rerank 协议。"""

    async def arerank(self, query, documents, *, top_n=5):
        """返回本地模型的候选相对下标与原始分数。"""
        return await self._send(
            {
                "model": self.settings.RERANK_MODEL,
                "query": query,
                "documents": documents,
                "top_n": top_n,
            },
            None,
            len(documents),
        )


class SafeRerankWrapper(RerankModel):
    """统一长度保护、分批合并和合法分数归一化。"""

    def __init__(self, provider: RerankModel, apply_sigmoid: bool = False):
        self.provider, self.apply_sigmoid = provider, apply_sigmoid
        self._concurrency = asyncio.Semaphore(3)

    def _score(self, score: float) -> float:
        """裁剪越界分数或执行数值稳定的 sigmoid 映射。"""
        if 0 <= score <= 1:
            return score
        if self.apply_sigmoid:
            ratio = math.exp(-abs(score))
            return 1 / (1 + ratio) if score > 0 else ratio / (1 + ratio)
        return min(1.0, max(0.0, score))

    async def _rank_batch(self, query, batch, top_n):
        """限制并发、请求精排并映射回候选原始下标。"""
        async with self._concurrency:
            results = await self.provider.arerank(
                query, [text for _, text in batch], top_n=min(top_n, len(batch))
            )
        return [RerankResult(batch[item.index][0], self._score(item.score)) for item in results]

    async def arerank(self, query, documents, *, top_n=5):
        """过滤空候选、截断输入并合并所有批次的最相关结果。"""
        if top_n <= 0:
            return []
        candidates = [(index, text[:2400]) for index, text in enumerate(documents) if text.strip()]
        tasks = [
            asyncio.create_task(self._rank_batch(query[:1000], candidates[i : i + 500], top_n))
            for i in range(0, len(candidates), 500)
        ]
        try:
            batches = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return sorted(
            (item for batch in batches for item in batch),
            key=lambda item: (-item.score, item.index),
        )[:top_n]

    async def health_check(self) -> bool:
        """将探活委托给已选择的底层精排适配器。"""
        return await self.provider.health_check()
