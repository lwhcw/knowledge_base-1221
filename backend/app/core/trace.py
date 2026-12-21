import sys
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

_trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")


def generate_trace_id() -> str:
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"tr_{date_part}_{uuid.uuid4().hex[:8]}"


def get_trace_id() -> str:
    return _trace_id_var.get()


def set_trace_id(trace_id: str) -> None:
    _trace_id_var.set(trace_id)


def configure_logging(log_level: str = "INFO") -> None:
    """配置 Loguru 结构化日志并自动注入 trace_id。"""
    logger.remove()

    def _patcher(record: dict) -> None:
        record["extra"]["trace_id"] = get_trace_id()

    logger.configure(patcher=_patcher)
    logger.add(
        sys.stdout,
        level=log_level.upper(),
        serialize=True,
        backtrace=False,
        diagnose=False,
    )


class TraceIdMiddleware(BaseHTTPMiddleware):
    """为每个 HTTP 请求注入并透传 X-Trace-Id。"""

    async def dispatch(self, request: Request, call_next) -> Response:
        incoming = request.headers.get("X-Trace-Id", "").strip()
        trace_id = incoming if incoming else generate_trace_id()
        token = _trace_id_var.set(trace_id)
        try:
            response = await call_next(request)
            response.headers["X-Trace-Id"] = trace_id
            return response
        finally:
            _trace_id_var.reset(token)
