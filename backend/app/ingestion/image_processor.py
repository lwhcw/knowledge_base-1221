"""M04 图片处理，导出 ImageProcessor 与 RawImage、ExtractedImage，供转换器归档图片。"""

import asyncio
import base64
import binascii
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from zoneinfo import ZoneInfo

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.db.minio import put_object_bytes, remove_object
from app.ingestion.converter import CorruptedFileError, UnsupportedFileFormatError
from app.models.document import KbDocumentImage

_MIME_BY_FORMAT = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
    "GIF": ("image/gif", "gif"),
}
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_ENCODED = (_MAX_IMAGE_BYTES + 2) // 3 * 4
_DATA_IMAGE = re.compile(r"data[ \t]*:[ \t]*image/", re.IGNORECASE)
_INLINE_IMAGE = re.compile(
    r"(?<!\\)!\[(?P<alt>(?:\\[^\r\n]|[^\\\]\r\n]){0,1024})\]\([ \t]*"
    r"(?P<angle><)?data:(?P<mime>image/[a-z0-9.+-]+);base64,"
    r"(?P<payload>[^\s<>()\"']*+)(?(angle)>)[ \t]*"
    r"(?:\"[^\"\r\n]*\"[ \t]*|'[^'\r\n]*'[ \t]*)?\)",
    re.IGNORECASE,
)
_NEARBY_CAPTION = re.compile(r"^[ \t]*(?:图注|图片说明)[ \t]*[:：][ \t]*(.+)$", re.MULTILINE)
_ZIP_IMAGE_LINK = re.compile(
    r"(?<!\\)!\[(?P<alt>(?:\\[^\r\n]|[^\\\]\r\n]){0,1024})\]\([ \t]*"
    r"(?P<angle><)?(?P<href>(?!https?://|data:|/?api/v1/|\{\{IMG:)[^\s<>()\"']+)(?(angle)>)[ \t]*"
    r"(?:\"[^\"\r\n]*\"[ \t]*|'[^'\r\n]*'[ \t]*)?\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RawImage:
    """待校验的图片字节、来源声明 MIME 与原文图注。"""

    content: bytes
    mime_type: str
    caption: str


@dataclass(frozen=True)
class ExtractedImage:
    """已归档图片的去重摘要与可写入标准 Markdown 的图片键。"""

    digest: bytes
    image_key: str


def _caption(alt: str, nearby: str) -> str:
    """优先使用 alt，缺省读取相邻显式图注并去除 Markdown 特殊字符。"""
    if not alt.strip() and (match := _NEARBY_CAPTION.search(nearby)):
        alt = match[1]
    if _DATA_IMAGE.search(alt):
        return "图片"
    caption = " ".join(re.sub(r"[\[\]()\\]", "", alt).split())
    return (caption or "图片")[:255]


def _decode_inline(match: re.Match[str], nearby: str) -> RawImage:
    """先限制编码长度，再解码内嵌对象；错误信息不回显图片内容。"""
    start, end = match.span("payload")
    if end - start > _MAX_ENCODED:
        raise UnsupportedFileFormatError("单张内嵌图片不能超过 10MB")
    try:
        content = base64.b64decode(match["payload"], validate=True)
    except (binascii.Error, ValueError):
        raise CorruptedFileError("Markdown 内嵌图片的 Base64 编码无效") from None
    return RawImage(content, match["mime"].lower(), _caption(match["alt"], nearby))


def _inline_images(markdown: str) -> tuple[list[re.Match[str]], list[RawImage]]:
    """定位和解码 Markdown 图片，未能解析的 data URI 不进入标准 Markdown。"""
    matches = []
    images = []
    start = 0
    for match in _INLINE_IMAGE.finditer(markdown):
        if _DATA_IMAGE.search(markdown, start, match.start()):
            raise UnsupportedFileFormatError("Base64 图片请使用 Markdown 内联图片语法")
        matches.append(match)
        images.append(_decode_inline(match, markdown[match.end() : match.end() + 256]))
        start = match.end()
    if _DATA_IMAGE.search(markdown, start):
        raise UnsupportedFileFormatError("Base64 图片请使用 Markdown 内联图片语法")
    return matches, images


def _inspect_image(raw: RawImage) -> tuple[str, str] | None:
    """校验真实文件格式、结构与尺寸，返回可归档格式或跳过过小的装饰图。"""
    allowed = {mime for mime, _ in _MIME_BY_FORMAT.values()}
    if raw.mime_type not in allowed or len(raw.content) > _MAX_IMAGE_BYTES:
        raise UnsupportedFileFormatError("内嵌图片仅允许不超过 10MB 的 PNG、JPEG、WebP 和 GIF")
    try:
        with Image.open(BytesIO(raw.content), formats=list(_MIME_BY_FORMAT)) as image:
            mime, extension = _MIME_BY_FORMAT[image.format]
            if mime != raw.mime_type:
                raise CorruptedFileError("内嵌图片内容与声明的 MIME 不一致")
            if (
                Image.MAX_IMAGE_PIXELS is not None
                and image.width * image.height > Image.MAX_IMAGE_PIXELS
            ):
                raise UnsupportedFileFormatError("内嵌图片像素数超过安全解码上限")
            tiny = (image.width < 32 and image.height < 32) or len(raw.content) < 1024
            image.verify()
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, SyntaxError):
        raise CorruptedFileError("内嵌图片损坏或尺寸无效") from None
    return None if tiny else (mime, extension)


def _sniff_image_mime(content: bytes) -> tuple[str, int, int] | None:
    """从原始图片字节嗅探真实 MIME 与宽高，用于 ZIP 抽取图片的格式识别与页眉小图过滤。"""
    if len(content) > _MAX_IMAGE_BYTES:
        return None
    try:
        with Image.open(BytesIO(content), formats=list(_MIME_BY_FORMAT)) as image:
            mime, _ = _MIME_BY_FORMAT[image.format]
            width, height = image.width, image.height
            image.verify()
            return mime, width, height
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, SyntaxError):
        return None


def _extract_zip_image_matches(
    markdown: str, zip_images: dict[str, bytes]
) -> tuple[list[re.Match[str]], list[RawImage | None]]:
    """定位 Markdown 中指向 MinerU ZIP 内嵌图片的相对链接，并过滤重复页眉/页脚小 Logo。"""
    matches: list[re.Match[str]] = []
    candidates: list[tuple[re.Match[str], bytes | None, str]] = []
    digest_counts: dict[bytes, int] = {}

    for match in _ZIP_IMAGE_LINK.finditer(markdown):
        href = match["href"].strip().lstrip("./")
        raw_bytes = zip_images.get(href) or zip_images.get(href.split("/")[-1])
        if raw_bytes is None:
            continue
        digest = sha256(raw_bytes).digest()
        digest_counts[digest] = digest_counts.get(digest, 0) + 1
        nearby = markdown[match.end() : match.end() + 256]
        candidates.append((match, raw_bytes, _caption(match["alt"], nearby)))

    raw_images: list[RawImage | None] = []
    for match, raw_bytes, caption in candidates:
        assert raw_bytes is not None
        matches.append(match)
        info = _sniff_image_mime(raw_bytes)
        if info is None:
            raw_images.append(None)
            continue
        mime, width, height = info
        digest = sha256(raw_bytes).digest()
        # M04 §4.1：同一小图标在多页重复出现（>3 次且 <200x200）视为页眉/页脚 Logo 直接丢弃
        if digest_counts[digest] > 3 and width < 200 and height < 200:
            raw_images.append(None)
            continue
        raw_images.append(RawImage(raw_bytes, mime, caption))
    return matches, raw_images


class ImageProcessor:
    """按文档版本保存私有图片并改写 Markdown，只在入库事务提交时开放代理访问。"""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """接收 Worker 的数据库会话工厂，使用现有 MinIO 私有图片桶。"""
        self.sessions = sessions
        self.bucket = get_settings().MINIO_BUCKET_IMAGES

    async def process_markdown(
        self,
        markdown: str,
        doc_id: int,
        version: int,
        visibility: str,
        zip_images: dict[str, bytes] | None = None,
    ) -> tuple[str, int]:
        """扫描 ZIP 相对图片链接与 Base64 内联图片并原位改写，返回标准 Markdown 与去重后的图片数。"""
        total_images = 0
        if zip_images:
            zip_matches, zip_raws = await asyncio.to_thread(
                _extract_zip_image_matches, markdown, zip_images
            )
            if zip_matches:
                valid_raws = [item for item in zip_raws if item is not None]
                uploaded = (
                    await self.extract_and_upload(valid_raws, doc_id, version, visibility)
                    if valid_raws
                    else []
                )
                by_hash = {image.digest: image.image_key for image in uploaded}
                parts = []
                start = 0
                for match, raw in zip(zip_matches, zip_raws, strict=True):
                    parts.append(markdown[start : match.start()])
                    if raw is not None and (key := by_hash.get(sha256(raw.content).digest())):
                        parts.append(f"![{raw.caption}]({{{{IMG:{key}}}}})")
                    start = match.end()
                parts.append(markdown[start:])
                markdown = "".join(parts)
                total_images += len(uploaded)

        matches, raw_images = await asyncio.to_thread(_inline_images, markdown)
        if not matches:
            return markdown, total_images

        images = await self.extract_and_upload(raw_images, doc_id, version, visibility)
        by_hash = {image.digest: image.image_key for image in images}
        parts = []
        start = 0
        for match, raw in zip(matches, raw_images, strict=True):
            parts.append(markdown[start : match.start()])
            if key := by_hash.get(sha256(raw.content).digest()):
                parts.append(f"![{raw.caption}]({{{{IMG:{key}}}}})")
            start = match.end()
        parts.append(markdown[start:])
        rewritten = "".join(parts)
        if _DATA_IMAGE.search(rewritten):
            raise CorruptedFileError("标准 Markdown 仍存在未转换的内嵌图片")
        return rewritten, total_images + len(images)

    async def extract_and_upload(
        self,
        raw_images: list[RawImage],
        doc_id: int,
        version: int,
        visibility: str,
    ) -> list[ExtractedImage]:
        """校验并去重，先登记不可访问的图片行，再把原始字节写入私有桶。"""
        entries = await asyncio.to_thread(self._prepare, raw_images, doc_id, version, visibility)
        if not entries:
            return []
        # 对象可能在 Worker 中止之前已写入，先提交不可访问的清单供下一次重试定点回收。
        async with self.sessions.begin() as db:
            db.add_all([row for _, row, _ in entries])
        for _, row, content in entries:
            upload = asyncio.create_task(
                put_object_bytes(self.bucket, row.minio_object_key, content, row.mime_type)
            )
            try:
                await asyncio.shield(upload)
            except asyncio.CancelledError:
                # MinIO 的线程写入无法立即取消，等它结束再按暂存清单回收对象。
                await asyncio.gather(upload, return_exceptions=True)
                raise
        return [image for image, _, _ in entries]

    @staticmethod
    def _prepare(
        raw_images: list[RawImage],
        doc_id: int,
        version: int,
        visibility: str,
    ) -> list[tuple[ExtractedImage, KbDocumentImage, bytes]]:
        """验证每种声明的 MIME，复用本版本中同一内容的第一个图片键。"""
        entries = []
        seen: dict[bytes, str] = {}
        date = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
        for raw in raw_images:
            digest = sha256(raw.content).digest()
            if digest in seen:
                if seen[digest] != raw.mime_type:
                    raise CorruptedFileError("同一内嵌图片的 MIME 声明不一致")
                continue
            seen[digest] = raw.mime_type
            if result := _inspect_image(raw):
                mime, extension = result
                key = f"img_{date}_{uuid4().hex[:8]}"
                row = KbDocumentImage(
                    doc_id=doc_id,
                    version=version,
                    image_key=key,
                    minio_object_key=f"{doc_id}/v{version}/{key}.{extension}",
                    mime_type=mime,
                    visibility=visibility,
                    caption_hint=_caption(raw.caption, ""),
                    is_deleted=1,
                )
                entries.append((ExtractedImage(digest, key), row, raw.content))
        return entries

    async def discard_staged(self, db: AsyncSession, doc_id: int, version: int) -> None:
        """只回收该版本未开放的图片对象，保留已生效图片与原始文件。"""
        rows = await db.scalars(
            select(KbDocumentImage).where(
                KbDocumentImage.doc_id == doc_id,
                KbDocumentImage.version == version,
                KbDocumentImage.is_deleted == 1,
            )
        )
        for row in rows:
            await remove_object(self.bucket, row.minio_object_key)
            await db.delete(row)
