"""M07 公共图片代理路由，导出二进制读取和 B 端批量签名。"""

from anyio import CancelScope
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse

from app.core.deps import DbSessionDep, get_b_context
from app.core.rate_limit import get_client_ip
from app.core.response import ApiResponse, ok
from app.db.redis import get_redis
from app.schemas.image import ImageSignBatchRequest, ImageSignBatchResponse
from app.services.image_proxy_service import ImageProxyService, release_image_object

router = APIRouter(prefix="/common/images", tags=["Common-Images"])
_INLINE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_authenticated = Depends(get_b_context)


class _ImageResponse(StreamingResponse):
    """将对象连接绑定到 ASGI 响应，发送失败或断开时也回收资源。"""

    def __init__(self, upstream, mime: str, headers: dict[str, str]):
        self.upstream = upstream
        super().__init__(
            ImageProxyService.stream_minio_object(upstream), media_type=mime, headers=headers
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette 可能用取消作用域终止流，清理阶段仍须归还连接。
            with CancelScope(shield=True):
                await release_image_object(self.upstream)


@router.post("/sign", response_model=ApiResponse[ImageSignBatchResponse])
async def sign_images(body: ImageSignBatchRequest, db=DbSessionDep, ctx=_authenticated):
    """批量返回当前 B 端账号可访问的代理 URL。"""
    return ok({"items": await ImageProxyService.sign_batch(db, body.image_keys, body.purpose, ctx)})


@router.get(
    "/{image_key}",
    response_class=StreamingResponse,
    responses={200: {"content": {"image/png": {}}}},
)
async def get_image(
    image_key: str,
    request: Request,
    db=DbSessionDep,
    token: str | None = None,
    authorization: str | None = Header(default=None),
):
    """核验在线图片或管理预览凭证，经私有 MinIO 流式返回对象。"""
    meta = await ImageProxyService.get_authorized_image_meta(
        db,
        get_redis(),
        image_key,
        token=token,
        auth_header=authorization,
        ip=get_client_ip(request),
    )
    # 图片发送时间由客户端决定，授权查询的事务无需占用连接到流结束。
    await db.rollback()
    upstream = await ImageProxyService.open_minio_object(meta.object_key, image_key=image_key)
    headers = {"Cache-Control": meta.cache_control, "X-Content-Type-Options": "nosniff"}
    length = upstream.headers.get("Content-Length")
    if length is not None:
        headers["Content-Length"] = length
    if meta.cache_control.startswith("private"):
        headers.update({"Pragma": "no-cache", "Vary": "Authorization"})
    else:
        headers["ETag"] = f'"{image_key}"'
    mime = meta.mime_type
    if mime not in _INLINE_TYPES:
        mime = "application/octet-stream"
        headers["Content-Disposition"] = "attachment"
    return _ImageResponse(upstream, mime, headers)
