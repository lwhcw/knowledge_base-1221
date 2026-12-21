from enum import IntEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.response import fail


class ErrorCode(IntEnum):
    """全局业务错误码（严格对齐 docs/specs/00 第 2.4 节）。"""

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
    """统一业务异常，携带精确业务错误码与 HTTP 状态码。"""

    def __init__(
        self,
        code: ErrorCode | int,
        message: str,
        http_status: int | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = message
        self.http_status = http_status or (self.code // 100 if self.code >= 10000 else 400)
        self.data = data


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(BusinessError)
    async def _business_error_handler(_: Request, exc: BusinessError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=fail(exc.code, exc.message, exc.data),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=fail(ErrorCode.VALIDATION_ERROR, "参数校验失败", {"errors": exc.errors()}),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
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
        logger.exception("Unhandled exception: {}", exc)
        return JSONResponse(
            status_code=500,
            content=fail(ErrorCode.INTERNAL_ERROR, "系统内部错误"),
        )
