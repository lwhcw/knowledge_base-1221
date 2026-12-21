"""统一 JSON 响应体与分页数据结构模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 2.1 节与红线 4 接口契约）。
核心职责：
- 定义所有非流式、非二进制 HTTP 接口的标准响应模型 `ApiResponse` 与分页模型 `PageData`。
- 提供轻量级 `ok()` / `fail()` 字典构造函数，自动附加当前请求的 `trace_id`。
核心对外导出：
- `ApiResponse`、`PageData`
- `ok()`、`fail()`
"""

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

from app.core.trace import get_trace_id

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """统一 JSON 响应体模型（与 docs/specs/00 第 2.1 节严格一致）。

    用于 FastAPI `response_model` 声明与 OpenAPI 文档生成；`trace_id` 默认从
    当前请求协程上下文动态获取。
    """

    code: int = 0
    message: str = "ok"
    data: T | None = None
    trace_id: str = Field(default_factory=get_trace_id)


class PageData(BaseModel, Generic[T]):
    """统一分页载体模型，置于 `ApiResponse.data` 内部。"""

    items: list[T]
    total: int
    page: int
    page_size: int


def ok(data: Any = None, message: str = "ok") -> dict[str, Any]:
    """构造成功状态的统一 JSON 响应字典。

    Args:
        data: 业务载荷，可为任意可 JSON 序列化的对象或 `None`。
        message: 人类可读的提示文案，默认为 `"ok"`。

    Returns:
        符合 `{"code": 0, "message": ..., "data": ..., "trace_id": ...}` 契约的字典。
    """
    return {
        "code": 0,
        "message": message,
        "data": data,
        "trace_id": get_trace_id(),
    }


def fail(code: int, message: str, data: Any = None) -> dict[str, Any]:
    """构造失败状态的统一 JSON 响应字典。

    Args:
        code: 业务错误码（参见 `app.core.exceptions.ErrorCode`）。
        message: 面向调用方的错误说明。
        data: 可选的附加错误详情（如字段校验错误列表）。

    Returns:
        符合 `{"code": code, "message": ..., "data": ..., "trace_id": ...}` 契约的字典。
    """
    return {
        "code": code,
        "message": message,
        "data": data,
        "trace_id": get_trace_id(),
    }
