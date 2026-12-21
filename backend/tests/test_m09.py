"""M09 模型与 MCP 离线验收，模拟上游响应以验证协议与降级。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from app.core.config import Settings
from app.providers.base import ChatMessage, RerankResult, WebSearchUnavailableError
from app.providers.embedding import OpenAICompatEmbeddingModel
from app.providers.llm import OpenAICompatChatModel
from app.providers.mcp_search import FallbackWebSearchTool, _arguments, _normalize
from app.providers.rerank import SafeRerankWrapper


async def test_embedding_protocol():
    """验证标准 Embeddings 路径与 1024 维向量。"""

    def send(request):
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 1024}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = OpenAICompatEmbeddingModel(client, Settings(EMBED_BASE_URL="http://localhost/v1"))
        assert len(await model.aembed_query("大理")) == 1024


async def test_rerank_batches_map_original_indices():
    """验证分批、截断和候选原始下标回映射。"""
    reranker = AsyncMock()
    reranker.arerank.side_effect = lambda q, docs, top_n: [RerankResult(len(docs) - 1, 0.9)]
    wrapper = SafeRerankWrapper(reranker)
    results = await wrapper.arerank("query", ["", "文" * 8000, *(["候选"] * 619)], top_n=5)
    assert [result.index for result in results] == [500, 620]
    batches = [call.args[1] for call in reranker.arerank.await_args_list]
    assert list(map(len, batches)) == [500, 120]
    assert len(batches[0][0]) == 2400


async def test_bocha_mapping_and_fallback():
    """博查响应归一化，并在主 MCP 不可用时调用备用工具。"""
    assert _arguments("bocha", "大理", 2, "week") == {
        "query": "大理",
        "count": 2,
        "freshness": "oneWeek",
    }
    response = SimpleNamespace(
        isError=False,
        structuredContent={
            "data": {
                "webPages": {
                    "value": [
                        {
                            "name": "来源",
                            "url": "https://example.org/a",
                            "summary": "摘要",
                            "datePublished": "2026-12-21",
                        }
                    ]
                }
            }
        },
    )
    items = _normalize(response, 2)
    assert (items[0].title, items[0].domain, items[0].published_at) == (
        "来源",
        "example.org",
        "2026-12-21",
    )
    primary, fallback = AsyncMock(), AsyncMock()
    primary.asearch.side_effect = WebSearchUnavailableError()
    fallback.asearch.return_value = items
    assert await FallbackWebSearchTool(primary, fallback).asearch("大理") == items


async def test_chat_retries_invalid_json_and_closes_stream():
    """结构化输出容错后返回字典，流式迭代退出时释放上游。"""
    completion = AsyncMock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)))
    model = OpenAICompatChatModel(client, "phase1-chat", 3)
    completion.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="无效 JSON"))]),
        SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content='```json\n{"ok": true}\n```'))
            ],
            usage=None,
        ),
    ]
    messages = [ChatMessage("user", "输出 JSON")]
    assert await model.ainvoke_json(messages) == {"ok": True}
    assert len(completion.await_args.kwargs["messages"]) == 2
    stream = AsyncMock()
    stream.__aenter__.return_value = stream
    stream.__aiter__.return_value = [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="大理"))])
    ]
    completion.side_effect = None
    completion.return_value = stream
    assert [delta async for delta in model.astream(messages)] == ["大理"]
    stream.__aexit__.assert_awaited_once()
