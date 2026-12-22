"""M04 Milvus 切片写入，导出 VectorWriter 与两类索引共用的 DocIndexMeta。"""

import asyncio
import math
from dataclasses import asdict, dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.db.milvus import get_milvus_client
from app.ingestion.chunker import DocChunk
from app.models.document import KbDocument
from app.providers.base import EmbeddingModel, UpstreamModelError

BATCH_SIZE = 32
_FIELDS = [
    "chunk_id",
    "dense_vector",
    "doc_id",
    "version",
    "visibility",
    "category",
    "destination_path",
    "valid_from_ts",
    "valid_to_ts",
    "is_enabled",
    "doc_title",
    "section_title",
    "content",
    "image_keys",
]


@dataclass(frozen=True)
class DocIndexMeta:
    """一次入库使用的文档索引标量，时间戳以 Asia/Shanghai 计算。"""

    doc_id: int
    version: int
    visibility: str
    category: str
    destination_path: str
    valid_from_ts: int
    valid_to_ts: int
    doc_title: str

    @classmethod
    def from_document(cls, document: KbDocument, version: int) -> "DocIndexMeta":
        """将 MySQL 权威元数据转换为索引字段，长期有效使用约定哨兵值。"""
        shanghai = ZoneInfo("Asia/Shanghai")
        start = datetime.combine(document.valid_from, time(0, 0), shanghai)
        end = (
            datetime.combine(document.valid_to, time(23, 59, 59), shanghai)
            if document.valid_to
            else None
        )
        return cls(
            document.id,
            version,
            document.visibility,
            document.category,
            document.destination_path,
            int(start.timestamp()),
            int(end.timestamp()) if end else 9999999999,
            document.title,
        )


class VectorWriter:
    """分批写入和更新 Milvus 标量，保留 BGE-M3 稠密向量与原生 BM25 契约。"""

    def __init__(self, embedding: EmbeddingModel) -> None:
        """使用 M09 的 EmbeddingModel 接口，不在入库层绑定具体厂商。"""
        self.embedding = embedding
        self.settings = get_settings()

    async def embed_and_insert(
        self,
        chunks: list[DocChunk],
        meta: DocIndexMeta,
        initial_enabled: bool,
        *,
        rebuild: bool = False,
        lock=None,
    ) -> int:
        """先验证向量维度及数值，再写入并返回确认的切片行数。"""
        client = await asyncio.to_thread(get_milvus_client)
        metadata = asdict(meta)
        # 完整标题保留在 MySQL 与 Markdown，Milvus 快照按 Schema UTF-8 字节上限写入。
        metadata["doc_title"] = meta.doc_title.encode()[:256].decode(errors="ignore")
        count = 0
        for start in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[start : start + BATCH_SIZE]
            vectors = await self.embedding.aembed_texts(
                [f"{c.section_title}\n{c.content}" for c in batch]
            )
            if len(vectors) != len(batch) or any(
                len(v) != self.settings.EMBED_DIM or not all(map(math.isfinite, v)) for v in vectors
            ):
                raise UpstreamModelError()
            rows = [
                {
                    **metadata,
                    "chunk_id": chunk.chunk_id,
                    "content": chunk.content,
                    "section_title": chunk.section_title.encode()[:512].decode(errors="ignore"),
                    "image_keys": chunk.image_keys,
                    "dense_vector": vector,
                    "is_enabled": initial_enabled,
                }
                for chunk, vector in zip(batch, vectors, strict=True)
            ]
            # 维护仅覆盖原主键，不能先删除可用切片。分批生成向量后重新确认锁归属。
            if rebuild and (lock is None or not await lock.owned()):
                raise RuntimeError("重建已失去文档锁")
            result = await asyncio.to_thread(
                client.upsert if rebuild else client.insert,
                self.settings.MILVUS_COLLECTION, rows, timeout=30
            )
            written = result["upsert_count" if rebuild else "insert_count"]
            if written != len(rows):
                raise RuntimeError("Milvus 未确认整批切片写入")
            count += written
        return count

    async def set_version_enabled(self, doc_id: int, version: int, enabled: bool) -> int:
        """更新指定版本的启停状态，不重新向量化，返回写入的行数。"""
        return await asyncio.to_thread(self._set_enabled, doc_id, version, enabled)

    def _set_enabled(self, doc_id: int, version: int, enabled: bool) -> int:
        """按一致性快照分批更新，省略由 BM25 Function 生成的字段。"""
        client = get_milvus_client()
        collection = self.settings.MILVUS_COLLECTION
        iterator = client.query_iterator(
            collection,
            batch_size=BATCH_SIZE,
            filter=f"doc_id == {doc_id:d} and version == {version:d}",
            output_fields=_FIELDS,
            consistency_level="Strong",
            timeout=30,
        )
        count = 0
        try:
            while rows := iterator.next():
                for row in rows:
                    row["is_enabled"] = enabled
                result = client.upsert(collection, rows, timeout=30)
                if result["upsert_count"] != len(rows):
                    raise RuntimeError("Milvus 未确认整批切片状态更新")
                count += result["upsert_count"]
        finally:
            iterator.close()
        return count

    @staticmethod
    async def delete_by_version(doc_id: int, version: int) -> None:
        """只删除指定文档版本的残留切片，以便重建同一组确定性主键。"""
        client = await asyncio.to_thread(get_milvus_client)
        await asyncio.to_thread(
            client.delete,
            get_settings().MILVUS_COLLECTION,
            filter=f"doc_id == {doc_id:d} and version == {version:d}",
            timeout=30,
        )

    @staticmethod
    async def delete_by_doc(doc_id: int) -> None:
        """删除指定文档所有版本的 Milvus 切片，供软删除级联清理调用。"""
        client = await asyncio.to_thread(get_milvus_client)
        # 集合已被外部删除时没有切片可删，允许继续清理图谱和对象。连接异常仍向上抛出。
        if not await asyncio.to_thread(
            client.has_collection, get_settings().MILVUS_COLLECTION, timeout=30
        ):
            return
        await asyncio.to_thread(
            client.delete,
            get_settings().MILVUS_COLLECTION,
            filter=f"doc_id == {doc_id:d}",
            timeout=30,
        )

    async def set_doc_enabled(self, doc_id: int, enabled: bool) -> int:
        """按文档 ID 批量更新全部版本的启停状态，供软删除时毫秒级退出检索。"""
        def _update() -> int:
            client = get_milvus_client()
            collection = self.settings.MILVUS_COLLECTION
            iterator = client.query_iterator(
                collection,
                batch_size=BATCH_SIZE,
                filter=f"doc_id == {doc_id:d}",
                output_fields=_FIELDS,
                consistency_level="Strong",
                timeout=10,
            )
            count = 0
            try:
                while rows := iterator.next():
                    for row in rows:
                        row["is_enabled"] = enabled
                    result = client.upsert(collection, rows, timeout=10)
                    count += result["upsert_count"]
            finally:
                iterator.close()
            return count

        return await asyncio.to_thread(_update)

    async def is_version_readable(
        self, doc_id: int, version: int, enabled: bool, expected_count: int
    ) -> bool:
        """从强一致读取确认目标版本按预期启停状态拿到完整切片。"""
        client = await asyncio.to_thread(get_milvus_client)
        rows = await asyncio.to_thread(
            client.query,
            self.settings.MILVUS_COLLECTION,
            filter=f"doc_id == {doc_id:d} and version == {version:d} and is_enabled == {str(enabled).lower()}",
            output_fields=["count(*)"],
            consistency_level="Strong",
            timeout=30,
        )
        return rows == [{"count(*)": expected_count}]
