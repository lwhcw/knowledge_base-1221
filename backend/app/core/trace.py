"""全链路追踪（trace_id）与结构化日志配置模块。

所属模块：Phase 0 公共基础（对应 AGENTS.md 第 4 节全链路追踪规范）。
核心职责：
- 通过异步协程安全的 `ContextVar` 在整个请求生命周期内传递 `trace_id`。
- 配置 Loguru 输出 JSON 结构化日志，并自动向每条日志注入当前协程的 `trace_id`。
- 提供 FastAPI/Starlette 中间件，实现 `X-Trace-Id` 的生成、透传与响应头回写。
核心对外导出：
- `generate_trace_id()`、`get_trace_id()`、`set_trace_id()`
- `configure_logging()`
- `TraceIdMiddleware`
"""

import sys
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# 使用 ContextVar 而非全局/线程变量，确保 asyncio 并发协程之间 trace_id 严格隔离
_trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")


def generate_trace_id() -> str:
    """生成全链路追踪 ID。

    格式与 docs/specs/00 第 2.1 节示例对齐：`tr_{YYYYMMDD}_{8位随机十六进制}`。

    Returns:
        新生成的全局唯一 trace_id 字符串。
    """
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"tr_{date_part}_{uuid.uuid4().hex[:8]}"


def get_trace_id() -> str:
    """获取当前协程上下文中的 trace_id。

    Returns:
        当前请求的 trace_id；若在请求上下文外（如启动阶段或后台任务未显式设置），返回 `"-"`。
    """
    return _trace_id_var.get()


def set_trace_id(trace_id: str) -> None:
    """显式设置当前协程上下文的 trace_id。

    适用于 Celery Worker 任务或单元测试等非 HTTP 入口场景。

    Args:
        trace_id: 要绑定到当前上下文的追踪 ID。
    """
    _trace_id_var.set(trace_id)


def configure_logging(log_level: str = "INFO") -> None:
    """初始化 Loguru 结构化日志并自动注入 trace_id。

    副作用：会清空 Loguru 默认的 stderr sink 并重建标准输出 JSON sink。

    Args:
        log_level: 日志级别名称（如 `"INFO"`、`"DEBUG"`），大小写不敏感。
    """
    logger.remove()

    def _patcher(record: dict) -> None:
        # 每次写日志时动态读取当前协程的 trace_id，避免跨请求串号
        record["extra"].setdefault("trace_id", get_trace_id())

    logger.configure(patcher=_patcher)
    # 关闭 backtrace/diagnose 避免生产异常堆栈把局部变量（如密钥、Token）打印到日志中
    logger.add(
        sys.stdout,
        level=log_level.upper(),
        serialize=True,
        backtrace=False,
        diagnose=False,
    )


class TraceIdMiddleware(BaseHTTPMiddleware):
    """HTTP 全链路追踪中间件，负责为每个请求注入并回传 `X-Trace-Id`。"""

    async def dispatch(self, request: Request, call_next) -> Response:
        """拦截 HTTP 请求，绑定 trace_id 到当前协程上下文并在响应头中回写。

        Args:
            request: 当前 Starlette/FastAPI 请求对象。
            call_next: 下游路由处理协程。

        Returns:
            附加了 `X-Trace-Id` 响应头的 HTTP 响应对象。
        """
        # 优先透传上游网关（如 Nginx）传入的 X-Trace-Id，便于跨层排障
        incoming = request.headers.get("X-Trace-Id", "").strip()
        trace_id = incoming if incoming else generate_trace_id()
        request.state.trace_id = trace_id
        token = _trace_id_var.set(trace_id)
        try:
            response = await call_next(request)
            response.headers["X-Trace-Id"] = trace_id
            return response
        finally:
            # 必须在 finally 中按 token 重置 ContextVar，防止协程/任务复用时泄漏上一请求的 trace_id
            _trace_id_var.reset(token)
