"""M09 模型工厂，统一装配进程级模型实例、探活和释放。"""

import asyncio
from functools import lru_cache
from typing import Literal

import httpx
from openai import AsyncOpenAI

from app.core.config import get_settings
from app.db.milvus import ensure_milvus_collection
from app.providers.base import ChatModel, EmbeddingModel, RerankModel, WebSearchTool
from app.providers.embedding import LocalInProcessEmbeddingModel, OpenAICompatEmbeddingModel
from app.providers.llm import OpenAICompatChatModel
from app.providers.mcp_search import FallbackWebSearchTool, McpWebSearchTool
from app.providers.rerank import (
    DashScopeRerankProvider,
    LocalCompatRerankProvider,
    SafeRerankWrapper,
)


class ProviderFactory:
    """按环境配置装配模型，复用异步客户端并遵循应用生命周期。"""

    def __init__(self, settings=None):
        self.settings = settings or get_settings()
        settings = self.settings
        self._http = httpx.AsyncClient()
        self._llm = AsyncOpenAI(
            base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY or "local", max_retries=0
        )
        self._chat = {
            tier: OpenAICompatChatModel(self._llm, model, timeout)
            for tier, model, timeout in (
                ("main", settings.LLM_MODEL, settings.LLM_TIMEOUT_SECONDS),
                ("light", settings.LLM_LIGHT_MODEL, settings.LLM_LIGHT_TIMEOUT_SECONDS),
                ("kg", settings.LLM_KG_MODEL, settings.LLM_KG_TIMEOUT_SECONDS),
            )
        }
        self._embed = (
            LocalInProcessEmbeddingModel(settings)
            if settings.EMBED_PROVIDER == "local_inprocess"
            else OpenAICompatEmbeddingModel(self._http, settings)
        )
        provider = (
            DashScopeRerankProvider
            if settings.RERANK_PROVIDER == "dashscope"
            else LocalCompatRerankProvider
        )
        self._rerank = SafeRerankWrapper(
            provider(self._http, settings), settings.RERANK_APPLY_SIGMOID
        )
        fallback = (
            McpWebSearchTool(settings, fallback=True)
            if settings.MCP_SEARCH_FALLBACK_SERVER_URL
            else None
        )
        self._search = FallbackWebSearchTool(McpWebSearchTool(settings), fallback)

    def get_chat_model(self, tier: Literal["main", "light", "kg"] = "main") -> ChatModel:
        """返回主问答、轻量任务或图谱抽取的聊天模型。"""
        return self._chat[tier]

    def get_embedding_model(self) -> EmbeddingModel:
        """返回稠密向量模型。"""
        return self._embed

    def get_rerank_model(self) -> RerankModel:
        """返回带安全截断和批处理的精排模型。"""
        return self._rerank

    def get_web_search_tool(self) -> WebSearchTool:
        """返回配置后的主备 MCP 搜索工具。"""
        return self._search

    async def startup_check(self) -> None:
        """初始化并强制核验向量集合元数据，避免混入不兼容向量空间。"""
        await ensure_milvus_collection()

    async def close_all(self) -> None:
        """关闭全部模型及工具持有的客户端。"""
        await asyncio.gather(self._llm.close(), self._http.aclose(), self._search.close())


@lru_cache
def get_provider_factory() -> ProviderFactory:
    """按进程复用当前配置的适配器工厂。"""
    return ProviderFactory()
