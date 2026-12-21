from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

from app.core.trace import get_trace_id

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """统一 JSON 响应体（与 docs/specs/00 第 2.1 节一致）。"""

    code: int = 0
    message: str = "ok"
    data: T | None = None
    trace_id: str = Field(default_factory=get_trace_id)


class PageData(BaseModel, Generic[T]):
    """统一分页结构。"""

    items: list[T]
    total: int
    page: int
    page_size: int


def ok(data: Any = None, message: str = "ok") -> dict[str, Any]:
    return {
        "code": 0,
        "message": message,
        "data": data,
        "trace_id": get_trace_id(),
    }


def fail(code: int, message: str, data: Any = None) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "data": data,
        "trace_id": get_trace_id(),
    }
