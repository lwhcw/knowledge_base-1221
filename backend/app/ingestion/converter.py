"""M04 文档统一转标准 Markdown 模块（云端 MinerU API v4 + Markdown 直接规范化）。

所属模块：M04 文档入库流水线（格式校验与转换层）
核心职责：
    - 校验上传原文件的扩展名白名单与文件头魔数（`.pdf`/`.docx`/`.md`/`.txt`）。
    - 将 `.pdf`、`.docx` 直接提交云端 MinerU API v4 解析；将 `.txt` 解码后按原段落封装为
      临时 `.docx` 提交云端 MinerU API v4 解析（原始 `.txt` 仍按原样归档至 MinIO）。
    - 对已有 `.md` 直接做字符集解码与换行符规范化。
    - 从 MinerU 结果 ZIP 中抽取 `.md` 正文与 `images/*` 原始图片字节，交由 `ImageProcessor`
      完成去重归档与 `{{IMG:...}}` 占位符改写。
核心对外导出：
    - 常量：`ALLOWED_FILE_EXTS`、`UPLOAD_FORMAT_ERROR_MSG`
    - 异常：`UnsupportedFileFormatError`、`CorruptedFileError`、`EmptyContentError`
    - 数据类：`ConvertResult`
    - 函数：`decode_text`、`decode_markdown`、`validate_raw_file`、`wrap_txt_to_docx`
    - 类：`DocumentConverter`
"""

from dataclasses import dataclass, field
from io import BytesIO
from pathlib import PurePosixPath
import time
import zipfile

from docx import Document as DocxDocument
import httpx
from loguru import logger

from app.core.config import get_settings

ALLOWED_FILE_EXTS = ("pdf", "docx", "md", "txt")
UPLOAD_FORMAT_ERROR_MSG = "文件格式不对，上传失败"
_ZIP_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


class UnsupportedFileFormatError(ValueError):
    """原文件超出当前转换器可处理的范围。"""


class CorruptedFileError(ValueError):
    """原文件包含非法字节、魔数不符或无法按支持的字符集解码。"""


class EmptyContentError(ValueError):
    """规范化后的文档没有可以入库的文本。"""


@dataclass(frozen=True)
class ConvertResult:
    """统一转换输出：标准换行 Markdown、ZIP 内嵌图片映射与使用的解析器标识。"""

    markdown: str
    zip_images: dict[str, bytes] = field(default_factory=dict)
    parser_used: str = "markdown_normalizer"


def decode_text(raw: bytes, label: str = "文本") -> str:
    """检查文本字节并按 UTF-8 BOM、GB18030 顺序解码。

    Args:
        raw: 原始文件字节。
        label: 错误日志中标识的文件类型名称。

    Returns:
        解码后的字符串。

    Raises:
        CorruptedFileError: 含 NUL 字节或两种中文常用编码均无法解码时抛出。
    """
    if b"\0" not in raw:
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    raise CorruptedFileError(f"{label}文件编码无效")


def decode_markdown(raw: bytes) -> str:
    """检查 Markdown 字节并按 UTF-8 BOM、GB18030 顺序解码。"""
    return decode_text(raw, "Markdown")


def validate_raw_file(raw: bytes, file_ext: str) -> None:
    """按 M03 §4.1 规则校验文件扩展名与文件头魔数，阻断伪装后缀或损坏文件。

    Args:
        raw: 原始文件字节流。
        file_ext: 小写无点扩展名（`pdf`/`docx`/`md`/`txt`）。

    Raises:
        UnsupportedFileFormatError: 扩展名不在白名单内。
        CorruptedFileError: 文件头魔数不匹配、压缩包损坏或文本编码非法。
        EmptyContentError: 文本类文件解码后仅含空白字符。
    """
    ext = file_ext.lower().lstrip(".")
    if ext not in ALLOWED_FILE_EXTS:
        raise UnsupportedFileFormatError(f"不支持的文件格式: .{ext}")
    if not raw:
        raise EmptyContentError("文件内容为空")

    if ext == "pdf":
        # PDF 标准文件头必须以 %PDF- 开头，防止改后缀伪装
        if not raw.startswith(b"%PDF-"):
            raise CorruptedFileError("PDF 文件头魔数无效")
        return

    if ext == "docx":
        # DOCX 为 ZIP 容器且必须包含 word/document.xml
        if not raw.startswith(b"PK\x03\x04"):
            raise CorruptedFileError("DOCX 文件头魔数无效")
        try:
            with zipfile.ZipFile(BytesIO(raw)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise CorruptedFileError("DOCX 缺少 word/document.xml")
        except zipfile.BadZipFile:
            raise CorruptedFileError("DOCX 压缩结构损坏") from None
        return

    text = decode_text(raw, "Markdown" if ext == "md" else "TXT")
    if not text.strip():
        raise EmptyContentError(f"{ext.upper()} 没有可入库的正文")


def wrap_txt_to_docx(text: str) -> bytes:
    """将纯文本按原有行序、段落与空行封装为临时内存 DOCX，供云端 MinerU v4 解析。

    Args:
        text: 已解码的纯文本字符串。

    Returns:
        合法 `.docx` 二进制字节流（仅用于云端提交，不覆盖 MinIO 中归档的原始 TXT）。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    doc = DocxDocument()
    for line in normalized.split("\n"):
        doc.add_paragraph(line)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _extract_mineru_zip(zip_bytes: bytes) -> tuple[str, dict[str, bytes]]:
    """解压 MinerU v4 返回的结果 ZIP，提取主 Markdown 正文与图片字节映射。

    Args:
        zip_bytes: MinerU `full_zip_url` 下载的 ZIP 字节流。

    Returns:
        `(markdown_text, zip_images)`，其中 `zip_images` 键为相对路径（如 `images/a.jpg`）
        与文件名，供后续 `ImageProcessor` 精确匹配改写。

    Raises:
        CorruptedFileError: ZIP 损坏或未找到 Markdown 文件。
        EmptyContentError: 提取出的 Markdown 为空。
    """
    try:
        with zipfile.ZipFile(BytesIO(zip_bytes)) as archive:
            names = [name for name in archive.namelist() if not name.endswith("/")]
            md_files = sorted(
                (name for name in names if name.lower().endswith(".md")),
                key=lambda item: (item.count("/"), item),
            )
            if not md_files:
                raise CorruptedFileError("MinerU 解析结果未包含 Markdown 文件")
            md_path = md_files[0]
            md_dir = PurePosixPath(md_path).parent
            markdown = decode_markdown(archive.read(md_path)).replace("\r\n", "\n").replace("\r", "\n")
            if not markdown.strip():
                raise EmptyContentError("MinerU 解析结果 Markdown 为空")

            zip_images: dict[str, bytes] = {}
            for name in names:
                ext = PurePosixPath(name).suffix.lower()
                if ext not in _ZIP_IMAGE_EXTS:
                    continue
                img_bytes = archive.read(name)
                entry_path = PurePosixPath(name)
                try:
                    rel = entry_path.relative_to(md_dir).as_posix()
                except ValueError:
                    rel = entry_path.as_posix()
                zip_images[rel] = img_bytes
                zip_images.setdefault(entry_path.name, img_bytes)
            return markdown, zip_images
    except zipfile.BadZipFile:
        raise CorruptedFileError("MinerU 返回的结果 ZIP 损坏") from None


def _pick_batch_item(data: dict) -> dict:
    """兼容 MinerU v4 批量查询返回的 `extract_result` 数组或顶层状态结构。"""
    items = data.get("extract_result")
    if isinstance(items, list) and items:
        return items[0]
    return data


def _convert_via_mineru_v4(upload_bytes: bytes, upload_name: str) -> ConvertResult:
    """通过云端 MinerU API v4 完成预签名上传、轮询与结果 ZIP 提取。

    严格遵循 M04 §4.1：
    1. `POST /api/v4/file-urls/batch` 申请预签名上传链接；
    2. 向预签名 OSS URL 执行 `PUT`（**不带 Authorization 与 Content-Type 请求头**防 OSS 403）；
    3. 轮询 `GET /api/v4/extract-results/batch/{batch_id}` 直至 `state == "done"`；
    4. 下载 `full_zip_url` 解压出 `.md` 与 `images/*`。

    Args:
        upload_bytes: 待提交的 PDF 或 DOCX 字节流。
        upload_name: 提交给 MinerU 的文件名（带 `.pdf` 或 `.docx` 后缀）。

    Returns:
        包含规范化 Markdown 与 ZIP 图片字节的 `ConvertResult`。

    Raises:
        RuntimeError: 未配置 Token、云端返回非零错误码、解析超时或网络异常（可由 Celery 重试）。
    """
    settings = get_settings()
    token = settings.MINERU_API_TOKEN.strip()
    if not token:
        raise RuntimeError("MINERU_API_TOKEN 未配置")

    base_url = settings.MINERU_API_BASE_URL.rstrip("/")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    payload = {
        "model_version": settings.MINERU_MODEL_VERSION,
        "enable_formula": settings.MINERU_ENABLE_FORMULA,
        "enable_table": settings.MINERU_ENABLE_TABLE,
        "language": settings.MINERU_LANGUAGE,
        "files": [{"name": upload_name, "is_ocr": settings.MINERU_IS_OCR}],
    }
    deadline = time.monotonic() + settings.MINERU_TIMEOUT_SECONDS
    poll_interval = max(1, settings.MINERU_POLL_INTERVAL_SECONDS)

    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        # 步骤 1：申请预签名上传链接
        resp = client.post(f"{base_url}/file-urls/batch", headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(f"MinerU 申请上传链接失败: {body.get('msg') or body}")
        data = body.get("data") or {}
        batch_id = data.get("batch_id")
        file_urls = data.get("file_urls") or []
        if not batch_id or not file_urls:
            raise RuntimeError("MinerU 未返回 batch_id 或 file_urls")
        first_url = file_urls[0]
        upload_url = first_url if isinstance(first_url, str) else (
            first_url.get("url") or first_url.get("upload_url")
        )
        if not upload_url:
            raise RuntimeError("MinerU 预签名上传链接为空")

        # 步骤 2：直接向预签名 OSS URL 执行 PUT（严禁附带 Authorization/Content-Type 头防 403）
        put_resp = client.put(upload_url, content=upload_bytes, timeout=60.0)
        put_resp.raise_for_status()

        # 步骤 3：轮询批量解析结果
        poll_url = f"{base_url}/extract-results/batch/{batch_id}"
        zip_url: str | None = None
        while time.monotonic() < deadline:
            poll_resp = client.get(poll_url, headers=headers)
            poll_resp.raise_for_status()
            poll_body = poll_resp.json()
            if poll_body.get("code") != 0:
                raise RuntimeError(f"MinerU 轮询接口返回错误: {poll_body.get('msg') or poll_body}")
            item = _pick_batch_item(poll_body.get("data") or {})
            state = str(item.get("state") or item.get("status") or "").lower()
            if state in {"done", "completed"}:
                zip_url = item.get("full_zip_url") or item.get("result_url")
                if not zip_url:
                    raise RuntimeError("MinerU 解析完成但未返回 full_zip_url")
                break
            if state in {"failed", "error"}:
                err_msg = item.get("err_msg") or "未知解析失败"
                logger.warning("MinerU 云端任务失败: batch_id={}, err={}", batch_id, err_msg)
                raise RuntimeError(f"MinerU 解析任务失败: {err_msg}")
            time.sleep(poll_interval)
        else:
            raise TimeoutError(f"MinerU 云端解析超时（>{settings.MINERU_TIMEOUT_SECONDS}s）")

        # 步骤 4：下载结果 ZIP 并解压 Markdown 与图片
        zip_resp = client.get(zip_url, timeout=60.0)
        zip_resp.raise_for_status()
        markdown, zip_images = _extract_mineru_zip(zip_resp.content)
        return ConvertResult(markdown=markdown, zip_images=zip_images, parser_used="mineru_v4")


class DocumentConverter:
    """统一文档转 Markdown 门面（保留抽象扩展点，支持 PDF/DOCX/TXT/MD）。"""

    @staticmethod
    def convert_with_assets(
        raw: bytes, file_ext: str, filename: str = "document"
    ) -> ConvertResult:
        """将任意白名单格式转换为标准 Markdown 并返回 ZIP 抽取的图片字节映射。

        Args:
            raw: 原始文件字节流。
            file_ext: 小写扩展名（`pdf`/`docx`/`md`/`txt`）。
            filename: 原始文件名（用于 MinerU 任务命名）。

        Returns:
            包含规范化 Markdown 与可选 `zip_images` 的 `ConvertResult`。
        """
        ext = file_ext.lower().lstrip(".")
        validate_raw_file(raw, ext)
        if ext == "md":
            markdown = decode_markdown(raw).replace("\r\n", "\n").replace("\r", "\n")
            if not markdown.strip():
                raise EmptyContentError("Markdown 没有可入库的正文")
            return ConvertResult(markdown=markdown, zip_images={}, parser_used="markdown_normalizer")

        stem = PurePosixPath(filename or "document").stem or "document"
        if ext == "txt":
            # TXT 按原段落封装为临时 DOCX 提交云端 MinerU，MinIO 仍保留原始 TXT
            docx_bytes = wrap_txt_to_docx(decode_text(raw, "TXT"))
            return _convert_via_mineru_v4(docx_bytes, f"{stem}.docx")

        return _convert_via_mineru_v4(raw, f"{stem}.{ext}")

    @staticmethod
    def convert_to_markdown(raw: bytes, file_ext: str) -> str:
        """返回统一换行的 Markdown 文本（保留向后兼容入口）。"""
        return DocumentConverter.convert_with_assets(raw, file_ext).markdown
