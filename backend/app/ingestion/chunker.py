"""M04 Markdown 分块，导出 DocChunk、MarkdownChunker 与图片占位符正则。"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from app.core.config import get_settings

IMAGE_PLACEHOLDER_RE = re.compile(r"\{\{IMG:(img_[a-zA-Z0-9_]+)\}\}")
_HEADING = re.compile(r"^ {0,3}(#{1,3})[ \t]+(.+)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_RULE = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*")
_SEPARATORS = ("\n\n", "\n", "。", "！", "？", "；", "，", " ")
MAX_CHUNK_BYTES = 8000


@dataclass(frozen=True)
class DocChunk:
    """可按文档和版本重建的确定性切片。"""

    chunk_id: str
    section_title: str
    content: str
    image_keys: list[str]


def _safe_end(text: str, start: int, end: int, byte_limit: int) -> int:
    """返回可写入 Milvus 的字符边界，避免切断图片占位符。"""
    end = start + len(text[start:end].encode()[:byte_limit].decode(errors="ignore"))
    for match in IMAGE_PLACEHOLDER_RE.finditer(text, start, end + 80):
        if match.start() >= end:
            break
        if match.end() > end:
            if match.start() == start:
                if len(match[0]) > byte_limit:
                    # 合法图片键至多 64 字节，超长用户输入不是可解析图片键。
                    break
                return match.end()
            return match.start()
    return end


def _windows(
    text: str,
    size: int,
    overlap: int = 0,
    byte_limit: int = MAX_CHUNK_BYTES,
) -> Iterator[str]:
    """按标点优先级续切，常规正文保留重叠，保护块续切时保留每个字符。"""
    start = 0
    while start < len(text):
        end = _safe_end(text, start, min(len(text), start + size), byte_limit)
        if end == start:
            raise ValueError("Markdown 表头过长，无法容纳表格内容")
        if overlap and end < len(text):
            minimum = start + max(1, (end - start) * 2 // 3)
            for separator in _SEPARATORS:
                position = text.rfind(separator, minimum, end)
                if position >= 0:
                    end = position + len(separator)
                    break
        yield text[start:end]
        if end == len(text):
            break
        next_start = max(start + 1, end - overlap)
        if overlap:
            for match in IMAGE_PLACEHOLDER_RE.finditer(text, start, end):
                if match.start() < next_start < match.end():
                    next_start = match.end()
        start = next_start


class MarkdownChunker:
    """按标题、代码围栏与表格组织 Markdown 切片。"""

    def __init__(self) -> None:
        """载入共享分块参数并限制重叠，保证窗口始终能够向前推进。"""
        settings = get_settings()
        self.size = max(1, settings.INGEST_CHUNK_SIZE)
        self.overlap = max(0, min(settings.INGEST_CHUNK_OVERLAP, self.size // 2))
        self.max_table = settings.INGEST_MAX_TABLE_CHARS

    def chunk(self, markdown: str, doc_id: int, version: int, doc_title: str) -> list[DocChunk]:
        """返回稳定主键、标题面包屑、内容和去重后的图片键。"""
        return [
            DocChunk(
                f"{doc_id}_v{version}_{seq:04d}",
                title,
                content,
                list(dict.fromkeys(IMAGE_PLACEHOLDER_RE.findall(content))),
            )
            for seq, (title, content) in enumerate(self._parts(markdown, doc_title), 1)
        ]

    def _parts(self, markdown: str, doc_title: str) -> Iterator[tuple[str, str]]:
        """先找标题和保护块，再单独切分普通正文。"""
        lines = markdown.splitlines(keepends=True)
        headings: dict[int, str] = {}
        prose: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            fence = _FENCE.match(line.rstrip("\n"))
            heading = _HEADING.match(line.rstrip("\n"))
            table = (
                index + 1 < len(lines)
                and "|" in line
                and "|" in lines[index + 1]
                and _TABLE_RULE.fullmatch(lines[index + 1])
            )
            if not (fence or heading or table):
                prose.append(line)
                index += 1
                continue
            title = " > ".join(headings.values()) or doc_title
            if (body := "".join(prose)).strip():
                yield from (
                    (title, item)
                    for item in _windows(body, self.size, self.overlap)
                    if item.strip()
                )
            prose.clear()
            if heading:
                level = len(heading[1])
                headings = {depth: value for depth, value in headings.items() if depth < level}
                headings[level] = re.sub(r"[ \t]+#+[ \t]*$", "", heading[2]).strip()
                index += 1
            elif fence:
                marker = fence[1]
                end = index + 1
                while end < len(lines):
                    end += 1
                    if re.fullmatch(rf" {{0,3}}{marker[0]}{{{len(marker)},}}\s*", lines[end - 1]):
                        break
                block = "".join(lines[index:end])
                yield from ((title, item) for item in _windows(block, MAX_CHUNK_BYTES))
                index = end
            else:
                end = index + 2
                while (
                    end < len(lines)
                    and "|" in lines[end]
                    and lines[end].strip()
                    and not _FENCE.match(lines[end])
                ):
                    end += 1
                yield from ((title, item) for item in self._table(lines[index:end]))
                index = end
        if (body := "".join(prose)).strip():
            title = " > ".join(headings.values()) or doc_title
            yield from (
                (title, item) for item in _windows(body, self.size, self.overlap) if item.strip()
            )

    def _table(self, lines: list[str]) -> Iterator[str]:
        """小表整块写入，大表按行续切并重复表头。"""
        block = "".join(lines)
        if len(block) <= self.max_table and len(block.encode()) <= MAX_CHUNK_BYTES:
            yield block
            return
        header = "".join(lines[:2])
        available = MAX_CHUNK_BYTES - len(header.encode())
        if available < 128:
            # 超长表头自身已无法作为同一个重复前缀，仍保留原文的完整字节。
            yield from _windows(block, MAX_CHUNK_BYTES)
            return
        char_limit = max(1, self.max_table - len(header))
        pending = ""
        for row in lines[2:]:
            for part in _windows(row, max(len(row), 1), byte_limit=available):
                combined = pending + part
                if pending and (len(combined) > char_limit or len(combined.encode()) > available):
                    yield header + pending
                    pending = part
                else:
                    pending = combined
        yield header + pending
