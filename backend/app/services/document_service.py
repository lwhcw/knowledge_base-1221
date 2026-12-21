"""M03 Markdown 上传、版本替换与预览，导出 DocumentService。"""

import asyncio
import json
import re
from datetime import datetime
from hashlib import sha256
from pathlib import PureWindowsPath
from zoneinfo import ZoneInfo

from loguru import logger
from minio.error import S3Error
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.db.milvus import get_milvus_client
from app.db.minio import put_object_bytes, read_object_bytes, remove_object
from app.db.mysql import get_session_factory
from app.db.redis import doc_distributed_lock
from app.ingestion.chunker import IMAGE_PLACEHOLDER_RE
from app.ingestion.converter import (
    CorruptedFileError,
    DocumentConverter,
    EmptyContentError,
    UnsupportedFileFormatError,
)
from app.ingestion.pipeline import MAX_FILE_BYTES
from app.models.dictionary import DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.models.user import SysUser
from app.schemas.document import (
    DocumentChunkItem,
    DocumentDetailResp,
    DocumentImageItem,
    DocumentMarkdownResp,
    DocumentUploadMeta,
    DocumentUploadResp,
    DocumentVersionItem,
)
from app.services.audit_service import AuditService
from app.tasks.ingest_tasks import ingest_document_task

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PREVIEW_LIMIT = 2 * 1024 * 1024
_UPLOAD_FIELDS = tuple(
    name for name in DocumentUploadResp.model_fields if name not in {"task_id", "created_at"}
)


class DocumentService:
    """维护 M03 文档与版本流水，提供 B 端上传、替换及预览。"""

    def __init__(self, db: AsyncSession) -> None:
        """复用请求数据库会话，保留统一配置以访问私有桶和切片集合。"""
        self.db = db
        self.settings = get_settings()

    async def upload_single(
        self,
        file: UploadFile,
        meta: DocumentUploadMeta,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> DocumentUploadResp:
        """归档原文并原子提交文档、版本、审计，再向 ingest_queue 派发处理任务。"""
        valid_from = meta.valid_from or datetime.now(_SHANGHAI).date()
        if meta.valid_to and meta.valid_to < valid_from:
            raise BusinessError(ErrorCode.INVALID_VALIDITY_RANGE, "失效日期不能早于生效日期")
        raw, original, stem, safe_filename = await self._read_upload(file)
        destination = await self.db.get(DictDestination, meta.destination_id)
        if not destination or not destination.is_enabled:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "所选目的地不存在或已禁用")
        if len(destination.path.encode()) > 256:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "目的地路径超过索引支持的 256 字节")

        doc = KbDocument(
            **meta.model_dump(exclude={"title", "valid_from"}),
            title=meta.title or stem[:200],
            valid_from=valid_from,
            destination_path=destination.path,
            minio_object_key="",
            file_ext="md",
            file_size=len(raw),
            created_by=user_id,
            updated_by=user_id,
        )
        self.db.add(doc)
        await self.db.flush()
        doc_id = doc.id
        key = f"{doc_id}/v1/{safe_filename}"
        try:
            await put_object_bytes(self.settings.MINIO_BUCKET_RAW, key, raw, "text/markdown")
            doc.minio_object_key = key
            self.db.add(
                KbDocumentVersion(
                    doc_id=doc_id,
                    version=1,
                    file_name=original[:255],
                    file_hash=sha256(raw).hexdigest(),
                    minio_object_key=key,
                    created_by=user_id,
                )
            )
            await AuditService.record(
                self.db,
                user_id=user_id,
                action="doc_upload",
                target_type="document",
                target_id=doc_id,
                trace_id=trace_id,
                ip=client_ip,
                detail={"version": 1, "file_size": len(raw)},
            )
            # MySQL 默认时间戳由服务端生成，显式异步读取以免返回响应时触发 ORM 懒加载。
            await self.db.refresh(doc, attribute_names=["created_at"])
            created_at = doc.created_at.replace(tzinfo=_SHANGHAI)
            snapshot = {field: getattr(doc, field) for field in _UPLOAD_FIELDS}
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            await self._cleanup_uncommitted_upload(doc_id, key)
            raise
        task_id = await self._dispatch_ingest(doc_id, 1, False, trace_id)
        return DocumentUploadResp(**snapshot, task_id=task_id, created_at=created_at)

    @staticmethod
    async def _read_upload(file: UploadFile) -> tuple[bytes, str, str, str]:
        """校验现有 Markdown 转换路径与 50MB 上限，返回原文和安全归档文件名。"""
        original = PureWindowsPath(file.filename or "").name
        stem, ext = PureWindowsPath(original).stem, PureWindowsPath(original).suffix.lower()
        if ext != ".md":
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, "当前单文件上传支持 .md 格式")
        if file.size is not None and not 0 < file.size <= MAX_FILE_BYTES:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, "文件大小须在 1 字节至 50MB 之间")
        raw = await file.read(MAX_FILE_BYTES + 1)
        if not 0 < len(raw) <= MAX_FILE_BYTES:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, "文件大小须在 1 字节至 50MB 之间")
        try:
            await asyncio.to_thread(DocumentConverter.convert_to_markdown, raw, "md")
        except (CorruptedFileError, EmptyContentError, UnsupportedFileFormatError) as error:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, str(error)) from None
        safe_stem = re.sub(r"[^\w.\-]|[\u0300-\u036f]", "_", stem).replace("..", "_").strip(".")
        return raw, original, stem, (safe_stem or "document")[:117] + ".md"

    async def upload_new_version(
        self,
        doc_id: int,
        file: UploadFile,
        remark: str | None,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> DocumentVersionItem:
        """归档替换文件并派发新版本。锁占用或已有待处理版本时返回 40902。"""
        raw, original, _, safe_filename = await self._read_upload(file)
        digest = sha256(raw).hexdigest()
        async with doc_distributed_lock(doc_id):
            # Redis 和文档行锁使版本号分配与 Worker 状态流转串行，避免覆盖同一归档键。
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            if not doc or doc.is_deleted:
                raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")
            in_progress = await self.db.scalar(
                select(KbDocumentVersion.version)
                .where(
                    KbDocumentVersion.doc_id == doc_id,
                    KbDocumentVersion.status.in_(("pending", "processing")),
                )
                .limit(1)
                .with_for_update()
            )
            if in_progress is not None:
                raise BusinessError(ErrorCode.DOC_LOCKED, "文档正在解析或版本替换中，请稍后重试")
            latest = await self.db.scalar(
                select(KbDocumentVersion.version)
                .where(KbDocumentVersion.doc_id == doc_id)
                .order_by(KbDocumentVersion.version.desc())
                .limit(1)
                .with_for_update()
            )
            current = await self._version(doc_id, doc.current_version, for_update=True)
            version = max(latest or 0, current.version) + 1
            warning = (
                "文件内容与当前版本一致"
                if current.status == "active" and digest == current.file_hash
                else None
            )
            key = f"{doc_id}/v{version}/{safe_filename}"
            try:
                await put_object_bytes(self.settings.MINIO_BUCKET_RAW, key, raw, "text/markdown")
                record = KbDocumentVersion(
                    doc_id=doc_id,
                    version=version,
                    file_name=original[:255],
                    file_hash=digest,
                    minio_object_key=key,
                    status="pending",
                    created_by=user_id,
                )
                self.db.add(record)
                await AuditService.record(
                    self.db,
                    user_id=user_id,
                    action="doc_replace",
                    target_type="document",
                    target_id=doc_id,
                    trace_id=trace_id,
                    ip=client_ip,
                    detail={"version": version, "file_size": len(raw), "remark": remark},
                )
                await self.db.flush()
                await self.db.refresh(record, attribute_names=["created_at"])
                # 这里仅提交新版流水，旧版本的主表字段由 Worker 在 D1 生效点更新。
                response = DocumentVersionItem(
                    version=version,
                    file_name=record.file_name,
                    status="pending",
                    created_at=record.created_at.replace(tzinfo=_SHANGHAI),
                    warning=warning,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                await self._cleanup_uncommitted_upload(doc_id, key, version=version)
                raise
        response.task_id = await self._dispatch_ingest(doc_id, version, True, trace_id)
        return response

    async def _dispatch_ingest(
        self, doc_id: int, version: int, is_replace: bool, trace_id: str
    ) -> str:
        """提交流水后派发入库任务，返回 Celery ID，派发失败时登记目标版本状态。"""
        try:
            task = await asyncio.to_thread(
                ingest_document_task.apply_async,
                (doc_id, version, is_replace, trace_id),
                queue="ingest_queue",
            )
        except Exception as error:  # noqa: BLE001 - 派发边界统一登记失败，避免任务长期停在 pending
            await self._mark_dispatch_failed(doc_id, version)
            logger.bind(doc_id=doc_id, version=version, error_type=type(error).__name__).error(
                "无法确认入库任务已派发"
            )
            raise BusinessError(ErrorCode.INTERNAL_ERROR, "入库任务派发失败") from None
        return task.id

    async def _cleanup_uncommitted_upload(self, doc_id: int, key: str, *, version: int = 1) -> None:
        """只在独立会话确认 MySQL 未提交时删除原文件，避免误删已提交记录的对象。"""
        try:
            async with get_session_factory()() as check:
                doc = await check.get(KbDocument, doc_id, with_for_update=True)
                if version == 1:
                    committed = doc is not None
                else:
                    committed = (
                        await check.scalar(
                            select(KbDocumentVersion.version)
                            .where(
                                KbDocumentVersion.doc_id == doc_id,
                                KbDocumentVersion.version == version,
                            )
                            .with_for_update()
                        )
                        is not None
                    )
                if not committed:
                    await remove_object(self.settings.MINIO_BUCKET_RAW, key)
        except Exception as error:  # noqa: BLE001 - 补偿失败不能覆盖原上传异常
            logger.bind(doc_id=doc_id, error_type=type(error).__name__).error(
                "原文件上传补偿未确认"
            )

    async def _mark_dispatch_failed(self, doc_id: int, version_number: int) -> None:
        """提交任务派发异常状态，已开始消费的任务仍保留其处理结果。"""
        async with self.db.begin():
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            version = await self.db.scalar(
                select(KbDocumentVersion)
                .where(
                    KbDocumentVersion.doc_id == doc_id,
                    KbDocumentVersion.version == version_number,
                )
                .with_for_update()
            )
            if doc and version and version.status == "pending":
                version.status = "failed"
                version.error_msg = "入库任务派发失败"
                if doc.current_version == version_number:
                    doc.parse_status = "failed"
                    doc.error_msg = version.error_msg

    async def _document(self, doc_id: int) -> KbDocument:
        """仅返回未软删除的文档，其他情况统一映射为 40401。"""
        doc = await self.db.get(KbDocument, doc_id)
        if not doc or doc.is_deleted:
            raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")
        return doc

    async def _version(
        self, doc_id: int, version: int, *, for_update: bool = False
    ) -> KbDocumentVersion:
        """读取指定版本行，版本不存在时返回统一业务错误。"""
        query = select(KbDocumentVersion).where(
            KbDocumentVersion.doc_id == doc_id, KbDocumentVersion.version == version
        )
        record = await self.db.scalar(query.with_for_update() if for_update else query)
        if not record:
            raise BusinessError(ErrorCode.NOT_FOUND, "文档版本不存在")
        return record

    async def get_detail(self, doc_id: int) -> DocumentDetailResp:
        """返回真实解析状态、版本统计、修改人和上海时区临期提示。"""
        doc = await self._document(doc_id)
        current = await self._version(doc_id, doc.current_version)
        latest = await self.db.scalar(
            select(KbDocumentVersion)
            .where(
                KbDocumentVersion.doc_id == doc_id,
            )
            .order_by(KbDocumentVersion.version.desc())
            .limit(1)
        )
        names = dict(
            (
                await self.db.execute(
                    select(SysUser.id, SysUser.display_name).where(
                        SysUser.id.in_({doc.created_by, doc.updated_by}),
                    )
                )
            ).all()
        )
        today = datetime.now(_SHANGHAI).date()
        remaining = (doc.valid_to - today).days if doc.valid_to else None
        status = "active"
        if not doc.is_enabled:
            status = "disabled"
        elif doc.valid_from > today:
            status = "scheduled"
        elif remaining is not None and remaining < 0:
            status = "expired"
        return DocumentDetailResp(
            **{field: getattr(doc, field) for field in _UPLOAD_FIELDS},
            latest_version=latest.version,
            latest_version_status=latest.status,
            effective_status=status,
            days_to_expire=remaining,
            expiring_soon=bool(doc.is_enabled and remaining is not None and 0 <= remaining <= 7),
            file_ext=doc.file_ext,
            file_size=doc.file_size,
            chunk_count=current.chunk_count,
            entity_count=current.entity_count,
            image_count=current.image_count,
            remark=doc.remark,
            error_msg=doc.error_msg,
            minio_object_key=doc.minio_object_key,
            md_object_key=doc.md_object_key,
            created_by_name=names.get(doc.created_by),
            updated_by_name=names.get(doc.updated_by),
            created_at=doc.created_at.replace(tzinfo=_SHANGHAI),
            updated_at=doc.updated_at.replace(tzinfo=_SHANGHAI),
        )

    async def get_markdown_preview(self, doc_id: int, version: int | None) -> DocumentMarkdownResp:
        """预览最多 2 MiB 标准 Markdown，图片映射仅使用该版本登记的对象。"""
        doc = await self._document(doc_id)
        record = await self._version(doc_id, version or doc.current_version)
        if not record.md_object_key:
            raise BusinessError(ErrorCode.NOT_FOUND, "标准 Markdown 尚未生成")
        try:
            raw = await read_object_bytes(
                self.settings.MINIO_BUCKET_MD, record.md_object_key, _PREVIEW_LIMIT + 1
            )
        except S3Error as error:
            if error.code in {"NoSuchKey", "NoSuchObject"}:
                raise BusinessError(ErrorCode.NOT_FOUND, "标准 Markdown 不存在") from None
            raise
        truncated = len(raw) > _PREVIEW_LIMIT
        content = raw[:_PREVIEW_LIMIT].decode(errors="ignore" if truncated else "strict")
        keys = await self.db.scalars(
            select(KbDocumentImage.image_key).where(
                KbDocumentImage.doc_id == doc_id,
                KbDocumentImage.version == record.version,
                KbDocumentImage.is_deleted == 0,
                KbDocumentImage.image_key.in_(set(IMAGE_PLACEHOLDER_RE.findall(content))),
            )
        )
        return DocumentMarkdownResp(
            doc_id=doc_id,
            version=record.version,
            content=content,
            truncated=truncated,
            image_url_map={key: f"/api/v1/common/images/{key}" for key in keys},
        )

    async def list_chunks(
        self, doc_id: int, version: int | None, page: int, page_size: int
    ) -> PageData[DocumentChunkItem]:
        """按版本和主键范围读取一页切片，避免高页码触发 Milvus 偏移限制。"""
        doc = await self._document(doc_id)
        record = await self._version(doc_id, version or doc.current_version)
        start = (page - 1) * page_size
        total = record.chunk_count
        seqs = range(1, total + 1)
        if total >= 10000:
            seqs = sorted(seqs, key=lambda seq: f"{seq:04d}")
        ids = [f"{doc_id}_v{record.version}_{seq:04d}" for seq in seqs[start : start + page_size]]
        rows = []
        if ids:
            client = await asyncio.to_thread(get_milvus_client)
            rows = await asyncio.to_thread(
                client.query,
                self.settings.MILVUS_COLLECTION,
                filter=f"doc_id == {doc_id:d} and version == {record.version:d} and chunk_id in {json.dumps(ids)}",
                output_fields=["chunk_id", "section_title", "content", "image_keys", "is_enabled"],
                consistency_level="Strong",
                timeout=10,
            )
        items = [
            DocumentChunkItem(**row, char_len=len(row["content"]))
            for row in sorted(rows, key=lambda item: item["chunk_id"])
        ]
        return PageData(items=items, total=total, page=page, page_size=page_size)

    async def list_images(self, doc_id: int, version: int | None) -> list[DocumentImageItem]:
        """返回指定版本已提交的图片，在线访问权限仍由 M07 代理实时校验。"""
        doc = await self._document(doc_id)
        record = await self._version(doc_id, version or doc.current_version)
        rows = await self.db.scalars(
            select(KbDocumentImage)
            .where(
                KbDocumentImage.doc_id == doc_id,
                KbDocumentImage.version == record.version,
                KbDocumentImage.is_deleted == 0,
            )
            .order_by(KbDocumentImage.id)
        )
        return [
            DocumentImageItem(
                image_key=row.image_key,
                mime_type=row.mime_type,
                visibility=row.visibility,
                caption_hint=row.caption_hint,
                url=f"/api/v1/common/images/{row.image_key}",
            )
            for row in rows
        ]
