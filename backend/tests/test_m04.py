"""M04 首次 Markdown 入库回归，覆盖图片归档、分块、向量与重试状态保护。"""

from base64 import b64encode
from io import BytesIO
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from PIL import Image

from app.ingestion import image_processor, pipeline, vector_writer
from app.ingestion.chunker import IMAGE_PLACEHOLDER_RE, MAX_CHUNK_BYTES, MarkdownChunker
from app.ingestion.converter import (
    CorruptedFileError,
    DocumentConverter,
    UnsupportedFileFormatError,
)
from app.ingestion.image_processor import ImageProcessor
from app.ingestion.vector_writer import DocIndexMeta, VectorWriter
from app.providers.base import UpstreamModelError


def _png(seed: int, size: int = 40) -> bytes:
    """生成可重复验证的有效 PNG，普通样本大于装饰图字节下限。"""
    image = Image.frombytes("RGB", (size, size), Random(seed).randbytes(size * size * 3))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_markdown_images_are_deduplicated_before_publication(monkeypatch):
    """相同图复用键，邻近图注与外链保留，图片在提交前只登记为暂存。"""
    db = AsyncMock()
    db.add_all = Mock()
    sessions = MagicMock()
    sessions.begin.return_value.__aenter__.return_value = db
    processor = ImageProcessor(sessions)
    upload = AsyncMock()
    monkeypatch.setattr(image_processor, "put_object_bytes", upload)
    first, second, icon = (b64encode(raw).decode() for raw in (_png(1), _png(2), _png(3, 9)))
    markdown = (
        f"# 接驳\n\n![路线\\[图\\]](data:image/png;base64,{first})\n"
        f'![另一处引用](<data:image/png;base64,{first}> "标题")\n'
        f"![](data:image/png;base64,{second})\n图注：站点示意\n"
        f"![小图标](data:image/png;base64,{icon})\n"
        "![外链](https://example.invalid/stop.png)"
    )
    updated, count = await processor.process_markdown(markdown, 17, 1, "internal")
    assert count == upload.await_count == 2
    keys = IMAGE_PLACEHOLDER_RE.findall(updated)
    assert keys[0] == keys[1] and keys[0] != keys[2]
    assert "![路线图]" in updated and "![站点示意]" in updated
    assert "小图标" not in updated and "data:image" not in updated
    assert "![外链](https://example.invalid/stop.png)" in updated
    staged = db.add_all.call_args.args[0]
    assert [row.image_key for row in staged] == [keys[0], keys[2]]
    assert all(row.is_deleted == 1 and row.visibility == "internal" for row in staged)
    assert all(row.minio_object_key.startswith("17/v1/") for row in staged)
    assert all(call.args[0] == processor.bucket for call in upload.await_args_list)
    chunks = MarkdownChunker().chunk(updated, 17, 1, "接驳")
    assert chunks[0].image_keys == [keys[0], keys[2]]


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("![图](data:image/png;base64,%)", CorruptedFileError),
        ("![图](data:image/jpeg;base64,{png})", CorruptedFileError),
        ("![图](data:image/svg+xml;base64,{png})", UnsupportedFileFormatError),
        ('<img src="data:image/png;base64,{png}">', UnsupportedFileFormatError),
    ],
)
@pytest.mark.asyncio
async def test_invalid_inline_images_do_not_create_assets(markup, expected, monkeypatch):
    """错误编码、伪装 MIME 或不支持的语法在登记和上传前被拦截。"""
    sessions = MagicMock()
    upload = AsyncMock()
    monkeypatch.setattr(image_processor, "put_object_bytes", upload)
    with pytest.raises(expected):
        await ImageProcessor(sessions).process_markdown(
            markup.format(png=b64encode(_png(1)).decode()), 7, 1, "public"
        )
    sessions.begin.assert_not_called()
    upload.assert_not_awaited()


def test_markdown_conversion_and_chunk_structure():
    """规范化中文字符集和换行，切片保留标题、代码围栏与表头。"""
    table = "| 站点 | 价格 |\n| --- | --- |\n" + "| 古城接驳站 | 10元 |\n" * 230
    raw = ("# 大理\r\n## 接驳\r\n\r\n" + table + "\n```text\n# 不是标题\n```\n").encode("gb18030")
    markdown = DocumentConverter.convert_to_markdown(raw, "md")
    chunks = MarkdownChunker().chunk(markdown, 1, 1, "旅游资料")
    tables = [chunk.content for chunk in chunks if chunk.content.startswith("|")]
    assert "\r" not in markdown and len(tables) > 1
    assert all(part.startswith("| 站点 | 价格 |\n| --- | --- |\n") for part in tables)
    assert sum(part.count("古城接驳站") for part in tables) == 230
    assert all(chunk.section_title == "大理 > 接驳" for chunk in chunks)
    assert chunks[-1].content == "```text\n# 不是标题\n```\n"


def test_chunk_byte_limit_and_image_placeholder():
    """字节边界附近的图片键完整归属后续切片，连续代码内容保持完整。"""
    text = "```\n" + "旅" * 2662 + "{{IMG:img_abcdefgh}}" + "行" * 1500 + "\n```"
    chunks = MarkdownChunker().chunk(text, 4, 1, "标题")
    assert all(len(chunk.content.encode()) <= MAX_CHUNK_BYTES for chunk in chunks)
    assert "".join(chunk.content for chunk in chunks) == text
    assert [key for chunk in chunks for key in chunk.image_keys] == ["img_abcdefgh"]
    assert [chunk.chunk_id for chunk in chunks] == ["4_v1_0001", "4_v1_0002"]


@pytest.mark.asyncio
async def test_vector_writer_stages_disabled_and_omits_sparse_vector(monkeypatch):
    """写入只传合法稠密向量，切片最初禁用，错误维度不写入。"""
    client = MagicMock()
    client.insert.return_value = {"insert_count": 1}
    monkeypatch.setattr(vector_writer, "get_milvus_client", lambda: client)
    embedding = AsyncMock()
    writer = VectorWriter(embedding)
    vector = [0.1] * writer.settings.EMBED_DIM
    embedding.aembed_texts.return_value = [vector]
    meta = DocIndexMeta(1, 1, "internal", "traffic", "/云南", 0, 9999999999, "标题")
    chunks = MarkdownChunker().chunk("# 标题\n一段有效文档", 1, 1, "文档")
    assert await writer.embed_and_insert(chunks, meta, False) == 1
    embedding.aembed_texts.assert_awaited_once_with(["标题\n一段有效文档"])
    row = client.insert.call_args.args[1][0]
    assert row["dense_vector"] == vector and row["is_enabled"] is False
    assert "sparse_vector" not in row
    client.insert.reset_mock()
    embedding.aembed_texts.return_value = [[float("nan")]]
    with pytest.raises(UpstreamModelError):
        await writer.embed_and_insert(chunks, meta, False)
    client.insert.assert_not_called()


@pytest.mark.parametrize("already_active", [False, True])
@pytest.mark.asyncio
async def test_ingest_cleanup_respects_committed_state(monkeypatch, already_active):
    """重试耗尽时仅回收未生效索引，已提交版本保持 ready。"""
    session_factory = MagicMock()
    monkeypatch.setattr(pipeline, "get_session_factory", lambda: session_factory)
    writer, graph = AsyncMock(), AsyncMock()
    ingest = pipeline.IngestPipeline(writer, graph, AsyncMock())
    discard = AsyncMock()
    monkeypatch.setattr(ingest.images, "discard_staged", discard)
    document = SimpleNamespace(
        parse_status="ready" if already_active else "processing", error_msg=None
    )
    version = SimpleNamespace(status="active" if already_active else "processing", error_msg=None)
    monkeypatch.setattr(ingest, "_load", AsyncMock(return_value=(document, version)))
    await ingest._rollback_staging(3, 1, RuntimeError("不可暴露原始异常"), terminal=True)
    if already_active:
        graph.delete_by_version.assert_not_awaited()
        writer.delete_by_version.assert_not_awaited()
        discard.assert_not_awaited()
        assert document.parse_status == "ready" and version.status == "active"
    else:
        graph.delete_by_version.assert_awaited_once_with(3, 1)
        writer.delete_by_version.assert_awaited_once_with(3, 1)
        assert discard.await_args.args[1:] == (3, 1)
        assert document.parse_status == version.status == "failed"
        assert "不可暴露" not in document.error_msg
