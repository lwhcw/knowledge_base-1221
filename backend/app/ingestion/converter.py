"""M04 Markdown 转换入口，导出 DocumentConverter 及不可重试的文档格式异常。"""


class UnsupportedFileFormatError(ValueError):
    """原文件超出当前转换器可处理的范围。"""


class CorruptedFileError(ValueError):
    """原文件包含非法字节或无法按支持的字符集解码。"""


class EmptyContentError(ValueError):
    """规范化后的文档没有可以入库的文本。"""


def decode_markdown(raw: bytes) -> str:
    """检查 Markdown 字节并按 UTF-8 BOM、GB18030 顺序解码。"""
    if b"\0" not in raw:
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    raise CorruptedFileError("Markdown 文件编码无效")


class DocumentConverter:
    """统一 Markdown 编码和换行，内嵌图片由后续 ImageProcessor 按版本归档。"""

    @staticmethod
    def convert_to_markdown(raw: bytes, file_ext: str) -> str:
        """返回统一换行的 Markdown 文本；不改写图片和外部链接。"""
        if file_ext != "md":
            raise UnsupportedFileFormatError("当前仅支持 Markdown 入库")
        markdown = decode_markdown(raw).replace("\r\n", "\n").replace("\r", "\n")
        if not markdown.strip():
            raise EmptyContentError("Markdown 没有可入库的正文")
        return markdown
