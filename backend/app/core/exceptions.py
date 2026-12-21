"""全局业务错误码、业务异常与 FastAPI 统一异常处理模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 2.4 节错误码规范）。
核心职责：
- 集中定义全系统 5 位数字业务错误码（前 3 位对应 HTTP 状态码，后 2 位为细分码）。
- 提供 `BusinessError` 供路由、服务层、安全与限流组件抛出可控业务异常。
- 将 `BusinessError`、参数校验错误、Starlette HTTP 异常及未捕获异常统一封装为标准 JSON 响应。
核心对外导出：
- `ErrorCode`、`BusinessError`、`register_exception_handlers()`
"""

from enum import IntEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.response import fail


class ErrorCode(IntEnum):
    """全局业务错误码枚举（严格对齐 docs/specs/00 第 2.4 节）。

    命名规则：非零错误码统一采用 5 位整数 `HTTP状态码(3位) + 业务细分码(2位)`，
    便于在未显式指定 `http_status` 时自动推导对应的 HTTP 状态码。
    """

    OK = 0
    VALIDATION_ERROR = 40001
    UNSUPPORTED_FILE = 40002
    INVALID_VALIDITY_RANGE = 40003
    DICT_IN_USE = 40004
    UNAUTHORIZED = 40101
    INVALID_CREDENTIALS = 40102
    USER_DISABLED = 40103
    FORBIDDEN = 40301
    ROLE_FORBIDDEN = 40302
    NOT_FOUND = 40401
    CONFLICT = 40901
    DOC_LOCKED = 40902
    RATE_LIMITED = 42901
    INTERNAL_ERROR = 50001
    MODEL_UPSTREAM_ERROR = 50201
    MCP_UPSTREAM_ERROR = 50202


class BusinessError(Exception):
    """统一业务异常类，用于携带精确的业务错误码、HTTP 状态码与可选错误详情。"""

    def __init__(
        self,
        code: ErrorCode | int,
        message: str,
        http_status: int | None = None,
        data: Any = None,
    ) -> None:
        """初始化业务异常。

        Args:
            code: 业务错误码，推荐使用 `ErrorCode` 枚举值。
            message: 返回给前端或调用方的可读错误说明。
            http_status: 可选的 HTTP 状态码；省略时由 5 位业务错误码前 3 位自动推导，否则默认 400。
            data: 可选的结构化错误上下文（如校验字段详情）。
        """
        super().__init__(message)
        self.code = int(code)
        self.message = message
        # 利用 5 位错误码前缀规则（如 40301 -> 403）自动推导 HTTP 状态码，减少调用方重复传参
        self.http_status = http_status or (self.code // 100 if self.code >= 10000 else 400)
        self.data = data


def register_exception_handlers(app: FastAPI) -> None:
    """向 FastAPI 应用注册全局异常处理器。

    确保所有建流前失败的请求均返回 docs/specs/00 第 2.1 节定义的统一 JSON 响应格式，
    且未预期异常不会将内部堆栈直接暴露给客户端。

    Args:
        app: 待注册异常处理器的 FastAPI 应用实例。
    """

    @app.exception_handler(BusinessError)
    async def _business_error_handler(_: Request, exc: BusinessError) -> JSONResponse:
        """处理主动抛出的业务异常，透传业务错误码与自定义 HTTP 状态码。"""
        return JSONResponse(
            status_code=exc.http_status,
            content=fail(exc.code, exc.message, exc.data),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        """将 FastAPI/Pydantic 请求参数校验失败统一映射为 400 / 40001。"""
        return JSONResponse(
            status_code=400,
            content=fail(ErrorCode.VALIDATION_ERROR, "参数校验失败", {"errors": exc.errors()}),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        """将框架级 HTTPException（如 404 路由不存在、401 鉴权缺失）映射为标准业务错误码。"""
        code_map = {
            401: ErrorCode.UNAUTHORIZED,
            403: ErrorCode.FORBIDDEN,
            404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CONFLICT,
            429: ErrorCode.RATE_LIMITED,
        }
        code = code_map.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
        return JSONResponse(
            status_code=exc.status_code,
            content=fail(code, str(exc.detail)),
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(_: Request, exc: Exception) -> JSONResponse:
        """兜底捕获未处理异常，记录完整错误日志并对外返回脱敏的 50001 响应。"""
        logger.exception("Unhandled exception: {}", exc)
        return JSONResponse(
            status_code=500,
            content=fail(ErrorCode.INTERNAL_ERROR, "系统内部错误"),
        )
