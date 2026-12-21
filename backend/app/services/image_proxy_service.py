"""M07 图片代理，导出 ImageProxyService 处理授权、签名与 MinIO 流。"""

import asyncio
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from loguru import logger
from minio.error import S3Error
from sqlalchemy import select

from app.core.config import get_settings
from app.core.deps import authenticate_b
from app.core.exceptions import BusinessError, ErrorCode
from app.core.security import ImageSignPurpose, sign_image_token, verify_image_token
from app.db.minio import get_minio_client
from app.models.document import KbDocument, KbDocumentImage
from app.schemas.image import IMAGE_KEY_PATTERN, ImageSignItem

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class AuthorizedImageMeta:
    """授权通过后的对象路径、响应 MIME 和缓存策略。"""

    object_key: str
    mime_type: str
    visibility: str
    cache_control: str


def _image_query():
    """只查询未软删除的图片及其所属文档。"""
    return (
        select(KbDocumentImage, KbDocument)
        .join(KbDocument, KbDocument.id == KbDocumentImage.doc_id)
        .where(KbDocumentImage.is_deleted == 0, KbDocument.is_deleted == 0)
    )


def _visibility(img, doc) -> str:
    """返回图片与文档的最严可见性。"""
    return "internal" if "internal" in (img.visibility, doc.visibility) else "public"


def _online(img, doc) -> bool:
    """依据上海日期及 MySQL 当前生效版本判定图片是否公开服务。"""
    today = datetime.now(_SHANGHAI).date()
    return (
        doc.is_enabled == 1
        and doc.parse_status == "ready"
        and img.version == doc.current_version
        and doc.valid_from <= today
        and (doc.valid_to is None or today <= doc.valid_to)
    )


def _not_found() -> BusinessError:
    """统一隐藏不可用图片的具体状态。"""
    return BusinessError(ErrorCode.NOT_FOUND, "图片不存在或已下架")


class ImageProxyService:
    """签发图片代理 URL，并对每次读取实施实时在线状态校验。"""

    generate_image_token = staticmethod(sign_image_token)

    @staticmethod
    def verify_image_token(token: str, expected_image_key: str) -> ImageSignPurpose | None:
        """返回通过校验的签名用途，非法令牌返回空值。"""
        valid, purpose = verify_image_token(expected_image_key, token)
        return purpose if valid else None

    @staticmethod
    def build_image_url(
        image_key: str,
        visibility: str,
        *,
        purpose: ImageSignPurpose = "online",
        ttl_seconds: int | None = None,
    ) -> str:
        """在线公开图使用裸 URL，内部图与管理预览返回短时签名地址。"""
        url = f"/api/v1/common/images/{image_key}"
        if visibility == "public" and purpose == "online":
            return url
        token, _ = sign_image_token(image_key, purpose, ttl_seconds)
        return f"{url}?token={token}"

    @staticmethod
    def compute_public_cache_max_age(valid_to: date | None) -> int:
        """计算公开缓存秒数，限制在有效期剩余时间及 60 秒内。"""
        if valid_to is None:
            return 60
        deadline = datetime.combine(valid_to, time(23, 59, 59), _SHANGHAI)
        return max(0, min(60, int((deadline - datetime.now(_SHANGHAI)).total_seconds())))

    @staticmethod
    async def get_authorized_image_meta(
        db,
        redis,
        image_key: str,
        *,
        token: str | None,
        auth_header: str | None,
        ip: str | None = None,
    ) -> AuthorizedImageMeta:
        """联查图片状态，按用途校验权限并返回代理所需的安全元数据。"""
        if not re.fullmatch(IMAGE_KEY_PATTERN, image_key):
            raise _not_found()
        row = (
            await db.execute(_image_query().where(KbDocumentImage.image_key == image_key))
        ).one_or_none()
        if row is None:
            raise _not_found()
        img, doc = row
        purpose = ImageProxyService.verify_image_token(token, image_key) if token else None
        visibility = _visibility(img, doc)
        cache = "private, no-store"
        # 管理预览签名独立绑定用途，且查询已排除软删除的记录。
        if purpose != "admin_preview":
            if visibility == "internal" and purpose != "online":
                try:
                    await authenticate_b(db, redis, auth_header)
                except BusinessError:
                    logger.bind(image_key=image_key, ip=ip, reason="credentials").warning(
                        "内部图片鉴权拒绝"
                    )
                    raise BusinessError(ErrorCode.FORBIDDEN, "无权访问该图片") from None
            # 在线签名和 JWT 只证明身份，不能绕过当前版本及有效期检查。
            if not _online(img, doc):
                raise _not_found()
            if visibility == "public":
                cache = f"public, max-age={ImageProxyService.compute_public_cache_max_age(doc.valid_to)}"
        return AuthorizedImageMeta(img.minio_object_key, img.mime_type, visibility, cache)

    @staticmethod
    async def sign_batch(
        db, image_keys: list[str], purpose: ImageSignPurpose, ctx
    ) -> list[ImageSignItem]:
        """按请求顺序返回去重后的签名结果，跳过已删除或不可用的图片。"""
        if purpose == "admin_preview" and ctx.role not in {"admin", "editor"}:
            raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "角色权限不足")
        keys = list(dict.fromkeys(image_keys))
        rows = await db.execute(_image_query().where(KbDocumentImage.image_key.in_(keys)))
        by_key = {img.image_key: (img, doc) for img, doc in rows}
        items = []
        for key in keys:
            row = by_key.get(key)
            if row is None or (purpose == "online" and not _online(*row)):
                continue
            visibility = _visibility(*row)
            url = f"/api/v1/common/images/{key}"
            expiry = None
            if purpose == "admin_preview" or visibility == "internal":
                token, expiry = sign_image_token(key, purpose)
                url += f"?token={token}"
            items.append(
                ImageSignItem(image_key=key, visibility=visibility, url=url, expires_at=expiry)
            )
        return items

    @staticmethod
    async def open_minio_object(object_key: str, *, image_key: str):
        """在建流前打开对象，缺失时返回 40401，其他异常交统一处理。"""
        opening = asyncio.create_task(
            asyncio.to_thread(
                get_minio_client().get_object, get_settings().MINIO_BUCKET_IMAGES, object_key
            )
        )
        try:
            return await asyncio.shield(opening)
        except asyncio.CancelledError:
            # 取消 asyncio 等待无法中断工作线程，完成后必须关闭可能已打开的连接。
            def release_on_finish(task):
                if not task.cancelled() and task.exception() is None:
                    asyncio.create_task(asyncio.to_thread(_release, task.result()))

            opening.add_done_callback(release_on_finish)
            raise
        except S3Error as exc:
            if exc.code not in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
                raise
            logger.bind(image_key=image_key, minio_object_key=object_key).warning("图片对象不存在")
            raise _not_found() from None

    @staticmethod
    async def stream_minio_object(response):
        """逐块读取已打开的 MinIO 对象，释放工作由响应层统一管理。"""
        while chunk := await asyncio.to_thread(response.read, 65536):
            yield chunk


def _release(response) -> None:
    """关闭对象主体并归还连接，即使关闭响应时遇到异常。"""
    try:
        response.close()
    finally:
        response.release_conn()


async def release_image_object(response) -> None:
    """在线程池释放 MinIO 对象，避免断开连接时阻塞事件循环。"""
    await asyncio.to_thread(_release, response)
