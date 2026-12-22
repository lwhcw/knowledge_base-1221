"""M04 文档统一转标准 Markdown 模块（云端 MinerU API v4 + 本地独立部署 MinerU HTTP 双适配器）。

所属模块：M04 文档入库流水线（格式校验与文档转换层）
核心职责：
    - 校验上传原文件的扩展名白名单与文件头魔数（`.pdf`/`.docx`/`.md`/`.txt`）。
    - 拆分清晰职责：
        1. `CloudMinerUAdapter`：开发环境云端 MinerU API v4（预签名上传 → 轮询 → ZIP 提取）。
        2. `LocalMinerUAdapter`：生产/内网独立部署 MinerU HTTP 服务（依据官方 `mineru-api`
           FastAPI `POST /file_parse` 契约，兼容 ZIP 与 JSON 返回，严格禁用重定向与外部拉取）。
        3. `_normalize_markdown`：已有 `.md` 直接编码解码与换行规范化。
        4. `wrap_txt_to_docx`：`.txt` 按原段落封装为临时 `.docx` 后提交 MinerU（MinIO 保留原 TXT）。
        5. `_extract_mineru_zip` / `_extract_mineru_json`：统一解析结果标准化为 `ConvertResult`。
    - 严格执行安全与降级约束：`APP_ENV=prod` 强制仅允许 `MINERU_MODE=local`；`local` 模式失败严禁回退云端或
      PyMuPDF4LLM/Docling 等本地 Python PDF 解析库；日志禁止输出文档正文、文件字节、Token 或签名地址。
核心对外导出：
    - 常量：`ALLOWED_FILE_EXTS`、`UPLOAD_FORMAT_ERROR_MSG`
    - 异常：`UnsupportedFileFormatError`、`CorruptedFileError`、`EmptyContentError`
    - 数据类：`ConvertResult`
    - 函数：`decode_text`、`decode_markdown`、`validate_raw_file`、`wrap_txt_to_docx`
    - 类：`CloudMinerUAdapter`、`LocalMinerUAdapter`、`DocumentConverter`
"""

import base64
import binascii
import time
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import httpx
from docx import Document as DocxDocument
from loguru import logger

from app.core.config import Settings, get_settings

ALLOWED_FILE_EXTS = ("pdf", "docx", "md", "txt")
UPLOAD_FORMAT_ERROR_MSG = "文件格式不对，上传失败"
_ZIP_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_MIME_BY_EXT = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class UnsupportedFileFormatError(ValueError):
    """原文件超出当前转换器可处理的范围。"""


class CorruptedFileError(ValueError):
    """原文件包含非法字节、魔数不符或无法按支持的字符集解码。"""


class EmptyContentError(ValueError):
    """规范化后的文档没有可以入库的文本。"""


@dataclass(frozen=True)
class ConvertResult:
    """统一转换输出：标准换行 Markdown、图片路径到字节的映射与实际解析器标识。"""

    markdown: str
    zip_images: dict[str, bytes] = field(default_factory=dict)
    parser_used: str = "markdown_normalizer"


def decode_text(raw: bytes, label: str = "文本") -> str:
    """检查文本字节并按 UTF-8 BOM、GB18030 顺序解码。

    Args:
        raw: 原始文件字节。
        label: 错误提示中标识的文件类型名称。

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
    """将纯文本按原有行序、段落与空行封装为临时内存 DOCX，供 MinerU 解析。

    Args:
        text: 已解码的纯文本字符串。

    Returns:
        合法 `.docx` 二进制字节流（仅用于提交 MinerU，不覆盖 MinIO 中归档的原始 TXT）。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    doc = DocxDocument()
    for line in normalized.split("\n"):
        doc.add_paragraph(line)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _normalize_markdown(raw: bytes) -> ConvertResult:
    """对已有 `.md` 原文件直接执行编码解码与统一换行符规范化。"""
    markdown = decode_markdown(raw).replace("\r\n", "\n").replace("\r", "\n")
    if not markdown.strip():
        raise EmptyContentError("Markdown 没有可入库的正文")
    return ConvertResult(markdown=markdown, zip_images={}, parser_used="markdown_normalizer")


def _extract_mineru_zip(zip_bytes: bytes) -> tuple[str, dict[str, bytes]]:
    """解压 MinerU 返回的结果 ZIP，提取主 Markdown 正文与图片字节映射。

    Args:
        zip_bytes: MinerU 返回的 ZIP 字节流（云端 `full_zip_url` 或本地 `response_format_zip=true`）。

    Returns:
        `(markdown_text, zip_images)`，其中 `zip_images` 键同时包含相对路径（如 `images/a.png`）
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
            markdown = (
                decode_markdown(archive.read(md_path)).replace("\r\n", "\n").replace("\r", "\n")
            )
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


def _decode_inline_image_value(value: object) -> bytes | None:
    """将本地 MinerU JSON 响应中的 Base64/Data URI 图片解码为原始字节；拒绝外部 URL。"""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    # 安全红线：严禁将响应中的 http(s) 外部地址作为拉取目标，防止 SSRF 与内网数据外泄
    if stripped.lower().startswith(("http://", "https://")):
        raise RuntimeError("本地 MinerU 响应包含外部图片地址，已按安全策略拒绝访问")
    if stripped.lower().startswith("data:") and "," in stripped:
        stripped = stripped.split(",", 1)[1].strip()
    try:
        return base64.b64decode(stripped, validate=True)
    except (binascii.Error, ValueError):
        return None


def _extract_mineru_json(payload: dict) -> tuple[str, dict[str, bytes]]:
    """标准化本地 MinerU FastAPI `/file_parse` 返回的 JSON 结构。

    兼容 `mineru-api` 两种常见响应形态：
    1. `{"results": {"<stem>": {"md_content": "...", "images": {"a.png": "data:image/png;base64,..."}}}}`
    2. `{"results": [{"md_content": "..." | "markdown": "...", "images": {...}}]}`
    """
    if not isinstance(payload, dict):
        raise TypeError("本地 MinerU 返回的 JSON 顶层结构非法")

    item: dict | None = None
    results = payload.get("results")
    if isinstance(results, dict) and results:
        first_val = next(iter(results.values()))
        if isinstance(first_val, dict):
            item = first_val
    elif isinstance(results, list) and results and isinstance(results[0], dict):
        item = results[0]
    elif "md_content" in payload or "markdown" in payload:
        item = payload

    if not item:
        raise RuntimeError("本地 MinerU JSON 响应缺少解析结果")

    raw_md = item.get("md_content")
    if not isinstance(raw_md, str):
        raw_md = item.get("markdown")
    if not isinstance(raw_md, str):
        raise TypeError("本地 MinerU JSON 响应缺少 Markdown 正文字段")

    markdown = raw_md.replace("\r\n", "\n").replace("\r", "\n")
    if not markdown.strip():
        raise EmptyContentError("本地 MinerU 解析结果 Markdown 为空")

    zip_images: dict[str, bytes] = {}
    images_map = item.get("images")
    if isinstance(images_map, dict):
        for raw_key, raw_val in images_map.items():
            img_bytes = _decode_inline_image_value(raw_val)
            if not img_bytes:
                continue
            key_path = PurePosixPath(str(raw_key))
            zip_images[key_path.as_posix()] = img_bytes
            zip_images.setdefault(key_path.name, img_bytes)
            zip_images.setdefault(f"images/{key_path.name}", img_bytes)
    return markdown, zip_images


def _pick_batch_item(data: dict) -> dict:
    """兼容云端 MinerU v4 批量查询返回的 `extract_result` 数组或顶层状态结构。"""
    items = data.get("extract_result")
    if isinstance(items, list) and items:
        return items[0]
    return data


class CloudMinerUAdapter:
    """开发和测试环境的 MinerU API v4 适配器，按环境配置统一解析公开与内部测试文档。"""

    @staticmethod
    def convert(upload_bytes: bytes, upload_name: str, settings: Settings) -> ConvertResult:
        """通过云端 MinerU API v4 完成预签名上传、轮询与结果 ZIP 提取。

        严格遵循 M04 §4.1：
        1. `POST /api/v4/file-urls/batch` 申请预签名上传链接；
        2. 向预签名 OSS URL 执行 `PUT`（**不带 Authorization 与 Content-Type 请求头**防 OSS 403）；
        3. 轮询 `GET /api/v4/extract-results/batch/{batch_id}` 直至 `state == "done"`；
        4. 下载 `full_zip_url` 解压出 `.md` 与 `images/*`。
        """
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
                raise RuntimeError("MinerU 云端申请上传链接失败")
            data = body.get("data") or {}
            batch_id = data.get("batch_id")
            file_urls = data.get("file_urls") or []
            if not batch_id or not file_urls:
                raise RuntimeError("MinerU 云端未返回 batch_id 或 file_urls")
            first_url = file_urls[0]
            upload_url = (
                first_url
                if isinstance(first_url, str)
                else (first_url.get("url") or first_url.get("upload_url"))
            )
            if not upload_url:
                raise RuntimeError("MinerU 云端预签名上传链接为空")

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
                    raise RuntimeError("MinerU 云端轮询接口返回业务错误")
                item = _pick_batch_item(poll_body.get("data") or {})
                state = str(item.get("state") or item.get("status") or "").lower()
                if state in {"done", "completed"}:
                    zip_url = item.get("full_zip_url") or item.get("result_url")
                    if not zip_url:
                        raise RuntimeError("MinerU 云端解析完成但未返回结果链接")
                    break
                if state in {"failed", "error"}:
                    # 仅记录 batch_id 与状态，严禁输出文档正文、Token 或签名地址
                    logger.bind(parser="mineru_cloud_v4", batch_id=batch_id, state=state).warning(
                        "MinerU 云端解析任务失败"
                    )
                    raise RuntimeError("MinerU 云端解析任务失败")
                time.sleep(poll_interval)
            else:
                raise TimeoutError(f"MinerU 云端解析超时（>{settings.MINERU_TIMEOUT_SECONDS}s）")

            # 步骤 4：下载结果 ZIP 并解压 Markdown 与图片
            zip_resp = client.get(zip_url, timeout=60.0)
            zip_resp.raise_for_status()
            markdown, zip_images = _extract_mineru_zip(zip_resp.content)
            return ConvertResult(
                markdown=markdown, zip_images=zip_images, parser_used="mineru_cloud_v4"
            )


class LocalMinerUAdapter:
    """独立部署内网 MinerU HTTP 服务适配器（依据官方 `mineru-api` `POST /file_parse` 契约）。"""

    @staticmethod
    def _build_auth_headers(settings: Settings) -> dict[str, str]:
        """构造可选内网服务认证头；未配置密钥时返回空字典。"""
        api_key = settings.MINERU_LOCAL_API_KEY.strip()
        if not api_key:
            return {}
        header_name = settings.MINERU_LOCAL_AUTH_HEADER.strip() or "Authorization"
        if header_name.lower() == "authorization" and not api_key.lower().startswith("bearer "):
            return {header_name: f"Bearer {api_key}"}
        return {header_name: api_key}

    @staticmethod
    def convert(upload_bytes: bytes, upload_name: str, settings: Settings) -> ConvertResult:
        """向内网独立部署的 MinerU HTTP 服务提交文件并标准化返回结果。

        安全约束：
            - 强制 `follow_redirects=False`，阻断任何 3xx 重定向防止文件/凭证外泄至公网。
            - 仅消费响应体直接返回的 ZIP 或 JSON 内嵌图片，绝不向外部 URL 发起二次请求。
            - 发生超时、连接失败或非 2xx 错误时直接抛出可重试异常，严禁回退云端或本地 Python 库。
            - 日志禁止输出文档正文、文件字节、鉴权令牌或完整签名地址。
        """
        base_url = settings.MINERU_LOCAL_BASE_URL.strip().rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RuntimeError("MINERU_LOCAL_BASE_URL 配置无效")

        ext = PurePosixPath(upload_name).suffix.lower().lstrip(".")
        content_type = _MIME_BY_EXT.get(ext, "application/octet-stream")
        headers = LocalMinerUAdapter._build_auth_headers(settings)
        form_data = {
            "parse_method": "ocr" if settings.MINERU_IS_OCR else "auto",
            "lang_list": settings.MINERU_LANGUAGE,
            "formula_enable": "true" if settings.MINERU_ENABLE_FORMULA else "false",
            "table_enable": "true" if settings.MINERU_ENABLE_TABLE else "false",
            "backend": settings.MINERU_LOCAL_BACKEND,
            "return_md": "true",
            "return_images": "true",
            "response_format_zip": "true",
        }
        files = {"files": (upload_name, upload_bytes, content_type)}

        try:
            # 强制关闭重定向（follow_redirects=False），防止恶意/误配 3xx 将文档或鉴权头转发至公网
            with httpx.Client(
                timeout=float(settings.MINERU_TIMEOUT_SECONDS),
                follow_redirects=False,
            ) as client:
                resp = client.post(
                    f"{base_url}/file_parse",
                    headers=headers,
                    data=form_data,
                    files=files,
                )
        except httpx.TimeoutException as error:
            logger.bind(
                parser="mineru_local_http", error_type=type(error).__name__
            ).warning("本地 MinerU 服务调用超时")
            raise TimeoutError(
                f"本地 MinerU 解析超时（>{settings.MINERU_TIMEOUT_SECONDS}s）"
            ) from None
        except httpx.HTTPError as error:
            logger.bind(
                parser="mineru_local_http", error_type=type(error).__name__
            ).warning("本地 MinerU 服务网络异常")
            raise RuntimeError("本地 MinerU 服务不可用") from None

        if 300 <= resp.status_code < 400:
            logger.bind(
                parser="mineru_local_http", status_code=resp.status_code
            ).error("本地 MinerU 返回重定向响应，已按安全策略阻断")
            raise RuntimeError("本地 MinerU 服务返回重定向响应，已阻断以防数据外泄")

        if resp.status_code >= 400:
            logger.bind(
                parser="mineru_local_http", status_code=resp.status_code
            ).warning("本地 MinerU 服务返回错误状态码")
            raise RuntimeError(f"本地 MinerU 解析失败（HTTP {resp.status_code}）")

        resp_content_type = (resp.headers.get("content-type") or "").lower()
        raw_content = resp.content
        if "application/zip" in resp_content_type or raw_content.startswith(b"PK\x03\x04"):
            markdown, zip_images = _extract_mineru_zip(raw_content)
        else:
            try:
                payload = resp.json()
            except ValueError:
                raise RuntimeError("本地 MinerU 返回非法的响应格式") from None
            markdown, zip_images = _extract_mineru_json(payload)

        return ConvertResult(
            markdown=markdown, zip_images=zip_images, parser_used="mineru_local_http"
        )


class DocumentConverter:
    """统一文档转 Markdown 门面（支持 PDF/DOCX/TXT/MD 及云端/内网 MinerU 路由）。"""

    @staticmethod
    def convert_with_assets(
        raw: bytes,
        file_ext: str,
        filename: str = "document",
        *,
        visibility: str = "public",
    ) -> ConvertResult:
        """将白名单格式文档转换为标准 Markdown 并返回抽取图片字节映射。

        路由策略：
            - `.md` 直接规范化，不调用任何 MinerU HTTP 服务。
            - `.pdf` / `.docx` 直传 MinerU；`.txt` 封装临时 `.docx` 提交 MinerU。
            - 统一按 `MINERU_MODE` 选择本地（`local`）或云端（`cloud`）适配器；生产环境由
              `Settings` 强校验锁定 `MINERU_MODE=local`，确保生产文档均在内网解析。

        Args:
            raw: 原始文件字节流。
            file_ext: 小写扩展名（`pdf`/`docx`/`md`/`txt`）。
            filename: 原始文件名（用于 MinerU 任务命名）。
            visibility: 来自 MySQL `kb_document.visibility` 的真实可见性（`public`/`internal`）。

        Returns:
            包含规范化 Markdown、图片映射与实际解析器标识的 `ConvertResult`。
        """
        _ = visibility
        ext = file_ext.lower().lstrip(".")
        validate_raw_file(raw, ext)
        if ext == "md":
            return _normalize_markdown(raw)

        stem = PurePosixPath(filename or "document").stem or "document"
        if ext == "txt":
            # TXT 按原段落封装为临时 DOCX 提交 MinerU，MinIO 仍保留原始 TXT
            upload_bytes = wrap_txt_to_docx(decode_text(raw, "TXT"))
            upload_name = f"{stem}.docx"
        else:
            upload_bytes = raw
            upload_name = f"{stem}.{ext}"

        settings = get_settings()
        if settings.MINERU_MODE == "local":
            return LocalMinerUAdapter.convert(upload_bytes, upload_name, settings)
        return CloudMinerUAdapter.convert(upload_bytes, upload_name, settings)

    @staticmethod
    def convert_to_markdown(
        raw: bytes, file_ext: str, *, visibility: str = "public"
    ) -> str:
        """返回统一换行的 Markdown 文本（保留向后兼容入口）。"""
        return DocumentConverter.convert_with_assets(
            raw, file_ext, visibility=visibility
        ).markdown
