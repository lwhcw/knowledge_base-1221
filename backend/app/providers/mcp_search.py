"""M09 MCP 联网搜索实现，导出主搜索工具和主备降级包装。"""

import asyncio
import json
import re
import shlex
from contextlib import asynccontextmanager, suppress
from time import monotonic, perf_counter
from urllib.parse import urlsplit

import anyio
import httpx
from loguru import logger
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from app.providers.base import WebSearchItem, WebSearchTool, WebSearchUnavailableError

_BOCHA_FRESHNESS = {"day": "oneDay", "week": "oneWeek", "month": "oneMonth", "all": "noLimit"}
_TAVILY_RANGE = {"day": "day", "week": "week", "month": "month", "all": None}


def _arguments(provider: str, query: str, top_k: int, freshness: str) -> dict:
    """按已选 MCP 搜索工具协议组装查询参数。"""
    if provider == "bocha":
        return {"query": query, "count": top_k, "freshness": _BOCHA_FRESHNESS[freshness]}
    if provider == "tavily":
        options = {"query": query, "max_results": top_k}
        if time_range := _TAVILY_RANGE[freshness]:
            options["time_range"] = time_range
        return options
    if provider == "zhipu":
        return {"search_query": query}
    return {"query": query, "top_k": top_k, "freshness": freshness}


def _parse_kv_text_blocks(text: str) -> list[dict]:
    """解析博查 MCP 等服务端返回的纯文本键值块（`Title: ...\nURL: ...\nDescription: ...`）。"""
    rows: list[dict] = []
    # 按空行或连续 Title: 分段提取多条搜索结果
    blocks = re.split(r"\n\s*\n|(?=^Title:\s)", text.strip(), flags=re.MULTILINE)
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        item: dict[str, str] = {}
        current_key: str | None = None
        for line in block.splitlines():
            m = re.match(r"^(Title|URL|Link|Description|Summary|Snippet|Published\s*date|Site\s*name)\s*:\s*(.*)$", line.strip(), re.IGNORECASE)
            if m:
                raw_key = m.group(1).lower().replace(" ", "_")
                val = m.group(2).strip()
                key_map = {
                    "title": "title",
                    "url": "url",
                    "link": "url",
                    "description": "snippet",
                    "summary": "snippet",
                    "snippet": "snippet",
                    "published_date": "published_at",
                    "site_name": "site_name",
                }
                mapped = key_map.get(raw_key)
                if mapped:
                    item[mapped] = val
                    current_key = mapped
            elif current_key == "snippet" and line.strip():
                item["snippet"] = (item.get("snippet", "") + " " + line.strip()).strip()
        if item.get("url") and (item.get("snippet") or item.get("title")):
            item.setdefault("snippet", item.get("title", ""))
            rows.append(item)
    return rows


def _rows(payload):
    """展开 MCP 结构化响应、JSON 文本块或博查纯文本键值块，拒绝未识别的数据结构。"""
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return []
        try:
            return _rows(json.loads(text))
        except json.JSONDecodeError:
            parsed = _parse_kv_text_blocks(text)
            if parsed:
                return parsed
            raise ValueError("MCP 搜索结果结构非法") from None
    if isinstance(payload, list):
        return [row for entry in payload for row in _rows(entry)]
    if isinstance(payload, dict):
        for key in (
            "structuredContent",
            "data",
            "webPages",
            "value",
            "results",
            "search_result",
            "result",
            "content",
        ):
            if key in payload and ("url" not in payload and "link" not in payload):
                return _rows(payload[key])
        if payload.get("type") == "text":
            return _rows(payload["text"])
        if "url" in payload or "link" in payload:
            return [payload]
    raise ValueError("MCP 搜索结果结构非法")


def _normalize(result, top_k: int) -> list[WebSearchItem]:
    """提取有效 HTTP(S) 来源、去重并截断摘要。"""
    if result.isError:
        raise ValueError("MCP 工具调用失败")
    payload = result.structuredContent
    if payload is None:
        payload = [block.text for block in result.content if block.type == "text"]
        if not payload:
            raise ValueError("MCP 搜索未返回文本或结构化结果")
    items = {}
    for row in _rows(payload):
        url = row.get("url") or row.get("link")
        snippet = row.get("summary") or row.get("snippet") or row.get("content")
        if not isinstance(url, str) or not isinstance(snippet, str) or not snippet.strip():
            continue
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or url in items:
            continue
        items[url] = WebSearchItem(
            str(row.get("name") or row.get("title") or parts.hostname),
            url,
            snippet[:500],
            parts.hostname,
            row.get("datePublished") or row.get("published_at") or row.get("published_date"),
        )
        if len(items) >= top_k:
            break
    return list(items.values())


class McpWebSearchTool(WebSearchTool):
    """通过官方 MCP SDK 执行有硬超时的只读查询。"""

    def __init__(self, settings, *, fallback=False):
        self.settings = settings
        self.url = (
            settings.MCP_SEARCH_FALLBACK_SERVER_URL if fallback else settings.MCP_SEARCH_SERVER_URL
        )
        self.tool = (
            settings.MCP_SEARCH_FALLBACK_TOOL_NAME if fallback else settings.MCP_SEARCH_TOOL_NAME
        )
        self.key = settings.MCP_SEARCH_FALLBACK_API_KEY if fallback else settings.MCP_SEARCH_API_KEY
        self._http = None
        self._stdio_task = None
        self._stdio_lock = asyncio.Lock()
        self._requests = asyncio.Queue()
        self._restart_after = 0.0

    @asynccontextmanager
    async def _http_session(self):
        """创建可重建的 MCP HTTP 会话，复用底层 HTTP 连接池。"""
        if self._http is None:
            self._http = httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self.key}"} if self.key else {},
                timeout=self.settings.MCP_SEARCH_TIMEOUT_SECONDS,
            )
        async with streamable_http_client(self.url, http_client=self._http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    async def _stdio_worker(self):
        """让同一个任务管理子进程和 SDK 取消作用域，串行处理请求。"""
        pending = None
        try:
            command, *args = shlex.split(self.url)
            env = {"MCP_SEARCH_API_KEY": self.key} if self.key else None
            async with stdio_client(StdioServerParameters(command=command, args=args, env=env)) as (
                read,
                write,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    while True:
                        operation, pending = await self._requests.get()
                        if not pending.done():
                            pending.set_result(await operation(session))
        except Exception:
            self._restart_after = monotonic() + 5
            if pending is None and not self._requests.empty():
                _, pending = self._requests.get_nowait()
            if pending is not None and not pending.done():
                pending.set_exception(WebSearchUnavailableError())

    async def _call(self, operation):
        """执行一次会话操作，stdio 使用持久子进程，HTTP 断连时重建一次。"""
        if self.settings.MCP_SEARCH_TRANSPORT == "stdio":
            async with self._stdio_lock:
                if self._stdio_task is None or self._stdio_task.done():
                    if monotonic() < self._restart_after:
                        raise WebSearchUnavailableError()
                    self._stdio_task = asyncio.create_task(self._stdio_worker())
                reply = asyncio.get_running_loop().create_future()
                self._requests.put_nowait((operation, reply))
                try:
                    return await reply
                except asyncio.CancelledError:
                    await self._close_stdio()
                    self._restart_after = monotonic() + 5
                    raise
        for attempt in range(2):
            try:
                async with self._http_session() as session:
                    return await operation(session)
            except* (httpx.NetworkError, httpx.RemoteProtocolError, anyio.EndOfStream):
                if attempt:
                    raise

    async def asearch(self, query, *, top_k=5, freshness="month"):
        """调用只读 MCP 工具，清洗结果，失败交由主备层降级。"""
        if not self.settings.MCP_SEARCH_ENABLED or top_k <= 0:
            return []
        start = perf_counter()
        status = "error"
        error_detail: str | None = None
        try:
            args = _arguments(self.settings.MCP_SEARCH_PROVIDER, query, top_k, freshness)
            result = await asyncio.wait_for(
                self._call(lambda session: session.call_tool(self.tool, arguments=args)),
                self.settings.MCP_SEARCH_TIMEOUT_SECONDS,
            )
            items = _normalize(result, top_k)
            status = "ok"
            return items
        except Exception as exc:
            error_detail = f"{type(exc).__name__}: {str(exc)[:300]}"
            raise WebSearchUnavailableError() from None
        finally:
            bound = logger.bind(
                provider=self.settings.MCP_SEARCH_PROVIDER,
                model=self.tool,
                latency_ms=int((perf_counter() - start) * 1000),
                status=status,
                token_usage=None,
            )
            if error_detail:
                bound.warning("MCP 搜索调用失败: {}", error_detail)
            else:
                bound.info("MCP 搜索调用")

    async def health_check(self) -> bool:
        """验证配置的工具是否由 MCP 服务端注册。"""
        if not self.settings.MCP_SEARCH_ENABLED:
            return True
        try:
            result = await asyncio.wait_for(
                self._call(lambda session: session.list_tools()),
                self.settings.MCP_SEARCH_TIMEOUT_SECONDS,
            )
            return any(tool.name == self.tool for tool in result.tools)
        except Exception:
            return False

    async def _close_stdio(self) -> None:
        """停止拥有子进程的任务并清理从未执行的请求。"""
        if self._stdio_task is not None:
            self._stdio_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._stdio_task
            self._stdio_task = None
        while not self._requests.empty():
            _, reply = self._requests.get_nowait()
            reply.cancel()

    async def close(self) -> None:
        """释放 HTTP 连接池与持久 stdio 子进程。"""
        await self._close_stdio()
        if self._http is not None:
            await self._http.aclose()
            self._http = None


class FallbackWebSearchTool(WebSearchTool):
    """对主工具故障切换备用，全部失败时返回空来源。"""

    def __init__(self, primary: WebSearchTool, fallback: WebSearchTool | None = None):
        self.tools = (primary, fallback) if fallback is not None else (primary,)

    async def asearch(self, query, *, top_k=5, freshness="month"):
        """优先调用主搜索工具，超时或格式错误时尝试备用。"""
        for tool in self.tools:
            try:
                return await tool.asearch(query, top_k=top_k, freshness=freshness)
            except WebSearchUnavailableError:
                continue
        logger.warning("MCP 搜索不可用，按配置降级为空结果")
        return []

    async def health_check(self) -> bool:
        """至少一个配置的工具可用时返回真。"""
        return any(await asyncio.gather(*(tool.health_check() for tool in self.tools)))

    async def close(self) -> None:
        """关闭主备搜索工具。"""
        await asyncio.gather(*(tool.close() for tool in self.tools))
