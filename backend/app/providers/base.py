"""M09 四类模型/工具的抽象接口、DTO 与标准错误。"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal

from app.core.exceptions import BusinessError, ErrorCode

Freshness = Literal["day", "week", "month", "all"]


@dataclass(frozen=True)
class ChatMessage:
    """聊天输入消息，含角色及文本。"""

    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True)
class ChatCompletionResult:
    """聊天完成结果、模型、用量和延迟。"""

    content: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int


@dataclass(frozen=True)
class RerankDocument:
    """精排文档文本及其原始下标。"""

    index: int
    text: str


@dataclass(frozen=True)
class RerankResult:
    """精排原始下标与标准化相关性分数。"""

    index: int
    score: float


@dataclass(frozen=True)
class WebSearchItem:
    """标准化联网来源，含原始 URL、摘要、域名与可选发布日期。"""

    title: str
    url: str
    snippet: str
    domain: str
    published_at: str | None = None


class UpstreamModelError(BusinessError):
    """将上游 LLM 或向量服务异常映射为 50201。"""

    def __init__(self):
        super().__init__(ErrorCode.MODEL_UPSTREAM_ERROR, "上游模型服务调用失败")


class RerankUnavailableError(Exception):
    """精排失效时供问答引擎触发独立相关性判据。"""


class WebSearchUnavailableError(BusinessError):
    """用于 MCP 主备降级的内部 50202 异常。"""

    def __init__(self):
        super().__init__(ErrorCode.MCP_UPSTREAM_ERROR, "联网搜索服务不可用")


class _HealthCheck(ABC):
    """统一模型和工具探活约定。"""

    @abstractmethod
    async def health_check(self) -> bool:
        """探测上游是否可用。"""


class ChatModel(_HealthCheck):
    """聊天模型，支持完整、流式及结构化输出。"""

    @abstractmethod
    async def ainvoke(
        self, messages: list[ChatMessage], *, temperature=0.2, max_tokens=None, timeout=None
    ) -> ChatCompletionResult:
        """返回聊天完成结果，服务失败抛出 UpstreamModelError。"""

    @abstractmethod
    def astream(
        self, messages: list[ChatMessage], *, temperature=0.2, max_tokens=None, timeout=None
    ) -> AsyncIterator[str]:
        """逐次返回文本增量，关闭迭代器会释放上游流。"""

    @abstractmethod
    async def ainvoke_json(
        self, messages: list[ChatMessage], *, temperature=0.0, max_tokens=None, timeout=None
    ) -> dict:
        """返回结构化 JSON 对象。"""


class EmbeddingModel(_HealthCheck):
    """仅输出稠密向量的模型。"""

    @abstractmethod
    async def aembed_texts(self, texts: list[str]) -> list[list[float]]:
        """批量转换文档文本，保持输入顺序。"""

    @abstractmethod
    async def aembed_query(self, text: str) -> list[float]:
        """返回在线查询文本的稠密向量。"""


class RerankModel(_HealthCheck):
    """给定查询和候选文本，返回相关性排序。"""

    @abstractmethod
    async def arerank(
        self, query: str, documents: list[str], *, top_n: int = 5
    ) -> list[RerankResult]:
        """返回最相关的候选原始下标与分数。"""


class WebSearchTool(_HealthCheck):
    """只读联网搜索工具。"""

    @abstractmethod
    async def asearch(
        self, query: str, *, top_k: int = 5, freshness: Freshness = "month"
    ) -> list[WebSearchItem]:
        """返回指定时效范围内的搜索来源。"""

    @abstractmethod
    async def close(self) -> None:
        """释放工具会话及网络资源。"""
