"""M09 LLM 实现，导出 OpenAICompatChatModel 适配标准兼容接口。"""

import asyncio
import json
import re
from dataclasses import asdict
from time import perf_counter

from loguru import logger
from openai import APIConnectionError, APIError, APIStatusError, BadRequestError

from app.providers.base import (
    ChatCompletionResult,
    ChatMessage,
    ChatModel,
    UpstreamModelError,
)


class OpenAICompatChatModel(ChatModel):
    """复用异步 OpenAI 客户端，按模型层级应用超时与重试。"""

    def __init__(self, client, model: str, timeout: int):
        self.client, self.model, self.timeout = client, model, timeout

    def _options(self, messages, temperature, max_tokens, timeout) -> dict:
        """构造兼容请求，同时兼容 ChatMessage dataclass 与普通 dict 消息，只在显式指定时发送 max_tokens。"""
        serialized = [
            {"role": m["role"], "content": m["content"]} if isinstance(m, dict) else asdict(m)
            for m in messages
        ]
        options = {
            "model": self.model,
            "messages": serialized,
            "temperature": temperature,
            "timeout": self.timeout if timeout is None else timeout,
        }
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        return options

    async def _create(self, **options):
        """重试瞬时异常，4xx 请求错误由调用方处理。"""
        for attempt, backoff in enumerate((0.5, 1.5, 0)):
            try:
                return await self.client.chat.completions.create(**options)
            except (APIConnectionError, APIStatusError) as exc:
                if (
                    attempt == 2
                    or isinstance(exc, APIStatusError)
                    and exc.status_code not in {429, 500, 502, 503, 504}
                ):
                    raise
                await asyncio.sleep(backoff)

    def _log(self, start: float, status: str, usage=None, error: str | None = None) -> None:
        """记录调用元数据，凭据与对话正文留在请求链路内。"""
        bound = logger.bind(
            provider="openai_compat",
            model=self.model,
            latency_ms=int((perf_counter() - start) * 1000),
            status=status,
            token_usage=usage,
        )
        if error:
            bound.warning("LLM 调用失败: {}", error)
        else:
            bound.info("LLM 调用")

    async def ainvoke(self, messages, *, temperature=0.2, max_tokens=None, timeout=None):
        """执行非流式调用并返回文本、用量及耗时。"""
        start = perf_counter()
        try:
            result = await self._create(**self._options(messages, temperature, max_tokens, timeout))
            content = result.choices[0].message.content
            if not isinstance(content, str):
                raise TypeError("无文本")
            usage = result.usage
            self._log(start, "ok", usage.total_tokens if usage else None)
            return ChatCompletionResult(
                content,
                result.model or self.model,
                usage.prompt_tokens if usage else None,
                usage.completion_tokens if usage else None,
                int((perf_counter() - start) * 1000),
            )
        except (APIError, AttributeError, IndexError, TypeError, ValueError) as exc:
            self._log(start, "error", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            raise UpstreamModelError() from None

    async def astream(self, messages, *, temperature=0.2, max_tokens=None, timeout=None):
        """逐次发送文本增量，取消或异常时关闭流，已发增量不重放。"""
        start = perf_counter()
        status = "cancelled"
        error_msg: str | None = None
        try:
            stream = await self._create(
                **self._options(messages, temperature, max_tokens, timeout), stream=True
            )
            async with stream:
                async for chunk in stream:
                    if chunk.choices and (text := chunk.choices[0].delta.content):
                        yield text
            status = "ok"
        except (APIError, AttributeError, IndexError, TypeError, ValueError) as exc:
            status = "error"
            error_msg = f"{type(exc).__name__}: {str(exc)[:300]}"
            raise UpstreamModelError() from None
        finally:
            self._log(start, status, error=error_msg)

    async def ainvoke_json(
        self, messages, *, temperature=0.0, max_tokens=None, timeout=None
    ) -> dict:
        """优先调用原生 JSON 模式，兼容不支持该参数的端点并纠正一次非法输出。"""
        start = perf_counter()
        options = self._options(messages, temperature, max_tokens, timeout)
        options["response_format"] = {"type": "json_object"}
        try:
            for attempt in range(2):
                try:
                    result = await self._create(**options)
                except BadRequestError as exc:
                    if (
                        "response_format" not in options
                        or "response_format" not in str(exc.body).lower()
                    ):
                        raise
                    del options["response_format"]
                    result = await self._create(**options)
                raw = (result.choices[0].message.content or "").strip()
                fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, re.S | re.I)
                try:
                    value = json.loads(fenced.group(1) if fenced else raw)
                    if isinstance(value, dict):
                        self._log(start, "ok", result.usage.total_tokens if result.usage else None)
                        return value
                except ValueError:
                    pass
                if attempt == 0:
                    options["messages"] = [
                        *options["messages"],
                        asdict(ChatMessage("user", "请严格仅输出合法 JSON，不要包含解释文字")),
                    ]
        except (APIError, AttributeError, IndexError, TypeError, ValueError) as exc:
            self._log(start, "error", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            raise UpstreamModelError() from None
        self._log(start, "error")
        raise UpstreamModelError()

    async def health_check(self) -> bool:
        """用最小生成请求验证所配置模型可用。"""
        try:
            await self.ainvoke([ChatMessage("user", "ping")], max_tokens=1)
        except UpstreamModelError:
            return False
        return True
