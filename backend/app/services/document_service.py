"""M03 知识库文档管理服务模块，覆盖 15 个 REST 接口的完整生命周期编排。

所属模块：M03 知识库文档管理（Service 层）
核心职责：
    - 单文件 / 批量上传（支持 `.pdf`/`.docx`/`.md`/`.txt` 魔数校验与 ≤50MB 限制）、原文件归档 MinIO、
      MySQL 事务提交与 Celery `ingest_queue` 派发。
    - 多维筛选分页列表（含上海时区 `effective_status`、目的地精确前缀与临期 ≤7 天高亮）。
    - 四维详情预览（标准 MD / Milvus 切片分页 / 图片列表 / Neo4j 子图 / 版本历史）与流式文件下载。
    - 版本替换（分布式锁 + 行锁保护旧版持续在线）、元数据热编辑与启停（零重向量化多库同步 + 补偿降级）、
      失败重试与软删除五库级联清理。
核心对外导出：
    - `DocumentService`
"""

import asyncio
import json
import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import PureWindowsPath
from typing import Literal
from zoneinfo import ZoneInfo

from loguru import logger
from minio.error import S3Error
from sqlalchemy import and_, asc, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.db.milvus import get_milvus_client
from app.db.minio import (
    get_minio_client,
    put_object_bytes,
    read_object_bytes,
    remove_object,
)
from app.db.mysql import get_session_factory
from app.db.neo4j import get_neo4j_driver
from app.db.redis import doc_distributed_lock
from app.ingestion.chunker import IMAGE_PLACEHOLDER_RE
from app.ingestion.converter import (
    ALLOWED_FILE_EXTS,
    UPLOAD_FORMAT_ERROR_MSG,
    CorruptedFileError,
    EmptyContentError,
    UnsupportedFileFormatError,
    validate_raw_file,
)
from app.ingestion.graph_writer import GraphWriter
from app.ingestion.pipeline import MAX_FILE_BYTES
from app.ingestion.vector_writer import VectorWriter
from app.models.dictionary import DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.models.user import SysUser
from app.schemas.document import (
    BatchUploadItemResult,
    BatchUploadResp,
    DocumentChunkItem,
    DocumentDetailResp,
    DocumentGraphEdge,
    DocumentGraphNode,
    DocumentGraphResp,
    DocumentImageItem,
    DocumentListItem,
    DocumentMarkdownResp,
    DocumentUpdateReq,
    DocumentUploadMeta,
    DocumentUploadResp,
    DocumentVersionItem,
)
from app.services.audit_service import AuditService
from app.services.metadata_sync_service import MetadataSyncService, bump_qa_cache_epoch
from app.tasks.ingest_tasks import (
    dispatch_delete_assets_task,
    dispatch_ingest_task,
    dispatch_sync_metadata_task,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PREVIEW_LIMIT = 2 * 1024 * 1024
_UPLOAD_FIELDS = tuple(
    name for name in DocumentUploadResp.model_fields if name not in {"task_id", "created_at"}
)
_MIME_BY_EXT = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "md": "text/markdown; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
}


def _compute_effective_status(
    is_enabled: int | bool, valid_from: date, valid_to: date | None, today: date
) -> tuple[Literal["active", "scheduled", "expired", "disabled"], bool, int | None]:
    """按上海时区当日日期计算生效状态、临期高亮与剩余有效天数。"""
    remaining = (valid_to - today).days if valid_to else None
    if not is_enabled:
        status: Literal["active", "scheduled", "expired", "disabled"] = "disabled"
    elif valid_from > today:
        status = "scheduled"
    elif remaining is not None and remaining < 0:
        status = "expired"
    else:
        status = "active"
    expiring_soon = bool(is_enabled and remaining is not None and 0 <= remaining <= 7)
    return status, expiring_soon, remaining


class DocumentService:
    """维护 M03 文档与版本流水，提供 B 端全部 15 个管理与预览接口的业务逻辑。"""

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
        raw, original, stem, file_ext, safe_filename = await self._read_upload(file)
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
            file_ext=file_ext,
            file_size=len(raw),
            created_by=user_id,
            updated_by=user_id,
        )
        self.db.add(doc)
        await self.db.flush()
        doc_id = doc.id
        key = f"{doc_id}/v1/{safe_filename}"
        try:
            await put_object_bytes(
                self.settings.MINIO_BUCKET_RAW,
                key,
                raw,
                _MIME_BY_EXT[file_ext],
            )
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
                detail={"version": 1, "file_ext": file_ext, "file_size": len(raw)},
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

    async def upload_batch(
        self,
        files: list[UploadFile],
        meta: DocumentUploadMeta,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> BatchUploadResp:
        """批量上传（1~20 个文件），单个文件格式或大小失败不影响其余文件正常入库。"""
        if not 1 <= len(files) <= 20:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "批量上传单次文件数须在 1 至 20 个之间")
        valid_from = meta.valid_from or datetime.now(_SHANGHAI).date()
        if meta.valid_to and meta.valid_to < valid_from:
            raise BusinessError(ErrorCode.INVALID_VALIDITY_RANGE, "失效日期不能早于生效日期")
        destination = await self.db.get(DictDestination, meta.destination_id)
        if not destination or not destination.is_enabled:
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "所选目的地不存在或已禁用")

        results: list[BatchUploadItemResult] = []
        succeeded = 0
        for item in files:
            file_name = PureWindowsPath(item.filename or "unnamed").name
            per_meta = meta.model_copy(update={"title": None})
            try:
                resp = await self.upload_single(item, per_meta, user_id, client_ip, trace_id)
                succeeded += 1
                results.append(
                    BatchUploadItemResult(
                        file_name=file_name,
                        success=True,
                        doc_id=resp.id,
                        task_id=resp.task_id,
                    )
                )
            except BusinessError as error:
                results.append(
                    BatchUploadItemResult(
                        file_name=file_name,
                        success=False,
                        error_code=error.code,
                        error_msg=error.message,
                    )
                )
            except Exception as error:  # noqa: BLE001 - 单项失败记录并继续处理其余文件
                logger.bind(file_name=file_name, error_type=type(error).__name__).warning(
                    "批量上传单项处理失败"
                )
                results.append(
                    BatchUploadItemResult(
                        file_name=file_name,
                        success=False,
                        error_code=ErrorCode.INTERNAL_ERROR,
                        error_msg="文件上传失败",
                    )
                )
        return BatchUploadResp(
            total=len(results),
            succeeded=succeeded,
            failed=len(results) - succeeded,
            results=results,
        )

    @staticmethod
    async def _read_upload(file: UploadFile) -> tuple[bytes, str, str, str, str]:
        """校验 4 种白名单格式、文件头魔数与 50MB 上限，返回原文、原名、主干、扩展名与安全归档名。"""
        original = PureWindowsPath(file.filename or "").name
        stem, suffix = PureWindowsPath(original).stem, PureWindowsPath(original).suffix.lower()
        file_ext = suffix.lstrip(".")
        if file_ext not in ALLOWED_FILE_EXTS:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, UPLOAD_FORMAT_ERROR_MSG)
        if file.size is not None and not 0 < file.size <= MAX_FILE_BYTES:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, UPLOAD_FORMAT_ERROR_MSG)
        raw = await file.read(MAX_FILE_BYTES + 1)
        if not 0 < len(raw) <= MAX_FILE_BYTES:
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, UPLOAD_FORMAT_ERROR_MSG)
        try:
            await asyncio.to_thread(validate_raw_file, raw, file_ext)
        except (CorruptedFileError, EmptyContentError, UnsupportedFileFormatError) as error:
            logger.bind(file_name=original, file_ext=file_ext).warning("文件格式校验未通过: {}", error)
            # 对齐 AGENTS.md 与 M03 §5.3：格式校验失败统一提示「文件格式不对，上传失败」
            raise BusinessError(ErrorCode.UNSUPPORTED_FILE, UPLOAD_FORMAT_ERROR_MSG) from None
        safe_stem = re.sub(r"[^\w.\-]|[\u0300-\u036f]", "_", stem).replace("..", "_").strip(".")
        max_stem = 120 - len(file_ext) - 1
        return raw, original, stem, file_ext, f"{(safe_stem or 'document')[:max_stem]}.{file_ext}"

    async def list_documents(
        self,
        *,
        destination_path: str | None = None,
        category: str | None = None,
        visibility: str | None = None,
        effective_status: str | None = None,
        parse_status: str | None = None,
        expiring_only: bool = False,
        keyword: str | None = None,
        sort_by: Literal["updated_at", "created_at", "valid_to"] = "updated_at",
        sort_order: Literal["asc", "desc"] = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> PageData[DocumentListItem]:
        """多维筛选分页查询文档列表，支持精确目的地前缀与临期 ≤7 天过滤。"""
        today = datetime.now(_SHANGHAI).date()
        soon_deadline = today + timedelta(days=7)
        conditions = [KbDocument.is_deleted == 0]

        if destination_path:
            prefix = destination_path.rstrip("/")
            # M03 §4.4：严格边界匹配，防止 /云南/大理 误匹配 /云南/大理州
            conditions.append(
                or_(
                    KbDocument.destination_path == prefix,
                    KbDocument.destination_path.like(f"{prefix}/%"),
                )
            )
        if category:
            conditions.append(KbDocument.category == category)
        if visibility:
            conditions.append(KbDocument.visibility == visibility)
        if parse_status:
            conditions.append(KbDocument.parse_status == parse_status)
        if keyword and keyword.strip():
            like_kw = f"%{keyword.strip()}%"
            conditions.append(or_(KbDocument.title.like(like_kw), KbDocument.remark.like(like_kw)))

        if effective_status == "disabled":
            conditions.append(KbDocument.is_enabled == 0)
        elif effective_status == "scheduled":
            conditions.append(and_(KbDocument.is_enabled == 1, KbDocument.valid_from > today))
        elif effective_status == "expired":
            conditions.append(
                and_(
                    KbDocument.is_enabled == 1,
                    KbDocument.valid_to.is_not(None),
                    KbDocument.valid_to < today,
                )
            )
        elif effective_status == "active":
            conditions.append(
                and_(
                    KbDocument.is_enabled == 1,
                    KbDocument.valid_from <= today,
                    or_(KbDocument.valid_to.is_(None), KbDocument.valid_to >= today),
                )
            )

        if expiring_only:
            conditions.append(
                and_(
                    KbDocument.is_enabled == 1,
                    KbDocument.valid_to.is_not(None),
                    KbDocument.valid_to <= soon_deadline,
                )
            )

        total = int(
            await self.db.scalar(select(func.count()).select_from(KbDocument).where(*conditions))
            or 0
        )
        if total == 0:
            return PageData(items=[], total=0, page=page, page_size=page_size)

        sort_col = {
            "updated_at": KbDocument.updated_at,
            "created_at": KbDocument.created_at,
            "valid_to": KbDocument.valid_to,
        }[sort_by]
        order_expr = asc(sort_col) if sort_order == "asc" else desc(sort_col)

        docs = list(
            await self.db.scalars(
                select(KbDocument)
                .where(*conditions)
                .order_by(order_expr, desc(KbDocument.id))
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        doc_ids = [doc.id for doc in docs]
        versions = list(
            await self.db.scalars(
                select(KbDocumentVersion)
                .where(KbDocumentVersion.doc_id.in_(doc_ids))
                .order_by(KbDocumentVersion.doc_id, desc(KbDocumentVersion.version))
            )
        )
        by_doc_ver: dict[tuple[int, int], KbDocumentVersion] = {}
        latest_by_doc: dict[int, KbDocumentVersion] = {}
        for ver in versions:
            by_doc_ver[(ver.doc_id, ver.version)] = ver
            latest_by_doc.setdefault(ver.doc_id, ver)

        user_ids = {doc.updated_by for doc in docs}
        names = dict(
            (
                await self.db.execute(
                    select(SysUser.id, SysUser.display_name).where(SysUser.id.in_(user_ids))
                )
            ).all()
        )

        items: list[DocumentListItem] = []
        for doc in docs:
            cur_ver = by_doc_ver.get((doc.id, doc.current_version))
            lat_ver = latest_by_doc.get(doc.id, cur_ver)
            eff_status, expiring_soon, remaining = _compute_effective_status(
                doc.is_enabled, doc.valid_from, doc.valid_to, today
            )
            items.append(
                DocumentListItem(
                    **{field: getattr(doc, field) for field in _UPLOAD_FIELDS},
                    effective_status=eff_status,
                    expiring_soon=expiring_soon,
                    days_to_expire=remaining,
                    latest_version=lat_ver.version if lat_ver else doc.current_version,
                    latest_version_status=lat_ver.status if lat_ver else "pending",
                    file_ext=doc.file_ext,
                    file_size=doc.file_size,
                    chunk_count=cur_ver.chunk_count if cur_ver else 0,
                    entity_count=cur_ver.entity_count if cur_ver else 0,
                    image_count=cur_ver.image_count if cur_ver else 0,
                    updated_by_name=names.get(doc.updated_by),
                    updated_at=doc.updated_at.replace(tzinfo=_SHANGHAI),
                )
            )
        return PageData(items=items, total=total, page=page, page_size=page_size)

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
        raw, original, _, file_ext, safe_filename = await self._read_upload(file)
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
                await put_object_bytes(
                    self.settings.MINIO_BUCKET_RAW, key, raw, _MIME_BY_EXT[file_ext]
                )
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
                    detail={
                        "version": version,
                        "file_ext": file_ext,
                        "file_size": len(raw),
                        "remark": remark,
                    },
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

    async def update_metadata(
        self,
        doc_id: int,
        req: DocumentUpdateReq,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> DocumentDetailResp:
        """热编辑文档元数据（零重向量化同步 Milvus 标量、Neo4j 关系属性与图片可见性）。"""
        async with doc_distributed_lock(doc_id):
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            if not doc or doc.is_deleted:
                raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")

            new_valid_from = req.valid_from if req.valid_from is not None else doc.valid_from
            if req.clear_valid_to:
                new_valid_to = None
            elif req.valid_to is not None:
                new_valid_to = req.valid_to
            else:
                new_valid_to = doc.valid_to
            if new_valid_to is not None and new_valid_to < new_valid_from:
                raise BusinessError(ErrorCode.INVALID_VALIDITY_RANGE, "失效日期不能早于生效日期")

            if req.destination_id is not None and req.destination_id != doc.destination_id:
                destination = await self.db.get(DictDestination, req.destination_id)
                if not destination or not destination.is_enabled:
                    raise BusinessError(ErrorCode.VALIDATION_ERROR, "所选目的地不存在或已禁用")
                if len(destination.path.encode()) > 256:
                    raise BusinessError(ErrorCode.VALIDATION_ERROR, "目的地路径超过索引支持的 256 字节")
                doc.destination_id = destination.id
                doc.destination_path = destination.path

            if req.title is not None:
                doc.title = req.title
            if req.category is not None:
                doc.category = req.category
            if req.tags is not None:
                doc.tags = req.tags
            if req.visibility is not None:
                doc.visibility = req.visibility
            if req.remark is not None:
                doc.remark = req.remark
            doc.valid_from = new_valid_from
            doc.valid_to = new_valid_to
            doc.updated_by = user_id

            # 同事务更新当前版本图片可见性，确保 M07 代理立即生效
            await self.db.execute(
                update(KbDocumentImage)
                .where(
                    KbDocumentImage.doc_id == doc_id,
                    KbDocumentImage.version == doc.current_version,
                    KbDocumentImage.is_deleted == 0,
                )
                .values(visibility=doc.visibility)
            )
            await AuditService.record(
                self.db,
                user_id=user_id,
                action="doc_update_meta",
                target_type="document",
                target_id=doc_id,
                trace_id=trace_id,
                ip=client_ip,
                detail=req.model_dump(mode="json", exclude_none=True),
            )
            await self.db.commit()
            await self.db.refresh(doc)

            await bump_qa_cache_epoch()
            sync_status: Literal["synced", "pending_compensation", "not_required"] = "not_required"
            if doc.parse_status == "ready":
                sync_status = await self._sync_or_enqueue_compensation(doc, trace_id)

        detail = await self.get_detail(doc_id)
        detail.sync_status = sync_status
        return detail

    async def toggle_status(
        self,
        doc_id: int,
        is_enabled: bool,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> DocumentDetailResp:
        """启用 / 禁用文档并实时热同步至 Milvus 与 Neo4j。"""
        async with doc_distributed_lock(doc_id):
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            if not doc or doc.is_deleted:
                raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")
            doc.is_enabled = int(is_enabled)
            doc.updated_by = user_id
            await AuditService.record(
                self.db,
                user_id=user_id,
                action="doc_toggle_status",
                target_type="document",
                target_id=doc_id,
                trace_id=trace_id,
                ip=client_ip,
                detail={"is_enabled": is_enabled},
            )
            await self.db.commit()
            await self.db.refresh(doc)

            await bump_qa_cache_epoch()
            sync_status: Literal["synced", "pending_compensation", "not_required"] = "not_required"
            if doc.parse_status == "ready":
                sync_status = await self._sync_or_enqueue_compensation(doc, trace_id)

        detail = await self.get_detail(doc_id)
        detail.sync_status = sync_status
        return detail

    async def _sync_or_enqueue_compensation(
        self, doc: KbDocument, trace_id: str
    ) -> Literal["synced", "pending_compensation"]:
        """尝试 5 秒内同步多库元数据，瞬时异常自动降级至 maintenance_queue 异步补偿。"""
        try:
            await MetadataSyncService.sync_document_metadata(
                None, doc, doc.current_version, timeout_seconds=5.0
            )
            return "synced"
        except Exception as error:  # noqa: BLE001 - 同步失败时平滑降级到异步补偿队列
            logger.bind(doc_id=doc.id, error_type=type(error).__name__).warning(
                "元数据实时同步失败，转入异步补偿通道"
            )
            await dispatch_sync_metadata_task(doc.id, doc.current_version, {}, trace_id)
            return "pending_compensation"

    async def retry_ingest(
        self,
        doc_id: int,
        version: int | None,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
    ) -> DocumentVersionItem:
        """对 `failed` 状态的目标版本（或最新失败版本）重置并重新投递入库任务。"""
        async with doc_distributed_lock(doc_id):
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            if not doc or doc.is_deleted:
                raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")

            if version is not None:
                record = await self._version(doc_id, version, for_update=True)
            else:
                record = await self.db.scalar(
                    select(KbDocumentVersion)
                    .where(
                        KbDocumentVersion.doc_id == doc_id,
                        KbDocumentVersion.status == "failed",
                    )
                    .order_by(desc(KbDocumentVersion.version))
                    .limit(1)
                    .with_for_update()
                )
                if not record:
                    raise BusinessError(ErrorCode.VALIDATION_ERROR, "该文档没有可重试的失败版本")

            if record.status != "failed":
                raise BusinessError(ErrorCode.VALIDATION_ERROR, "仅允许对解析失败的版本发起重试")

            # 校验原文件在 MinIO 仍存在，避免派发必败任务
            try:
                await asyncio.to_thread(
                    get_minio_client().stat_object,
                    self.settings.MINIO_BUCKET_RAW,
                    record.minio_object_key,
                )
            except S3Error as error:
                if error.code in {"NoSuchKey", "NoSuchObject"}:
                    raise BusinessError(ErrorCode.NOT_FOUND, "原文件已不存在，无法重试") from None
                raise

            record.status = "pending"
            record.error_msg = None
            is_replace = record.version > 1 and doc.current_version != record.version
            if doc.current_version == record.version:
                doc.parse_status = "pending"
                doc.error_msg = None
            await AuditService.record(
                self.db,
                user_id=user_id,
                action="doc_retry",
                target_type="document",
                target_id=doc_id,
                trace_id=trace_id,
                ip=client_ip,
                detail={"version": record.version, "is_replace": is_replace},
            )
            await self.db.commit()
            response = DocumentVersionItem(
                version=record.version,
                file_name=record.file_name,
                status="pending",
                created_at=record.created_at.replace(tzinfo=_SHANGHAI),
            )
        response.task_id = await self._dispatch_ingest(doc_id, record.version, is_replace, trace_id)
        return response

    async def mark_deleted(
        self,
        doc_id: int,
        user_id: int,
        client_ip: str | None,
        trace_id: str,
        expected_version: int | None = None,
        job_id: str | None = None,
    ) -> None:
        """锁内提交软删除及审计。批量操作必须与选中版本一致并且没有待切换版本。"""
        async with doc_distributed_lock(doc_id):
            doc = await self.db.get(
                KbDocument, doc_id, populate_existing=True, with_for_update=True
            )
            if not doc or doc.is_deleted:
                raise BusinessError(ErrorCode.NOT_FOUND, "文档不存在")

            if expected_version is not None:
                pending = await self.db.scalar(
                    select(KbDocumentVersion.id).where(
                        KbDocumentVersion.doc_id == doc_id,
                        KbDocumentVersion.status.in_(("pending", "processing")),
                    ).limit(1).with_for_update()
                )
                if pending or doc.current_version != expected_version:
                    raise BusinessError(ErrorCode.CONFLICT, "版本已变化或正在入库，请重新选择")
            doc.is_deleted = 1
            doc.is_enabled = 0
            doc.updated_by = user_id
            await self.db.execute(
                update(KbDocumentImage)
                .where(KbDocumentImage.doc_id == doc_id, KbDocumentImage.is_deleted == 0)
                .values(is_deleted=1)
            )
            await AuditService.record(
                self.db,
                user_id=user_id,
                action="doc_delete",
                target_type="document",
                target_id=doc_id,
                trace_id=trace_id,
                ip=client_ip,
                detail={"current_version": doc.current_version, "job_id": job_id},
            )
            await self.db.commit()

        await bump_qa_cache_epoch()

    async def soft_delete(
        self, doc_id: int, user_id: int, client_ip: str | None, trace_id: str
    ) -> None:
        """单条删除先提交权威状态，再快速禁用索引并派发物理清理。"""
        await self.mark_deleted(doc_id, user_id, client_ip, trace_id)
        # 尽力在 3 秒内把 Milvus 与 Neo4j 全部版本置为禁用，确保毫秒级退出检索
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    VectorWriter(None).set_doc_enabled(doc_id, False),  # type: ignore[arg-type]
                    GraphWriter().set_doc_enabled(doc_id, False),
                ),
                timeout=3.0,
            )
        except Exception as error:  # noqa: BLE001 - MySQL 已标记软删除，后续异步任务负责兜底清理
            logger.bind(doc_id=doc_id, error_type=type(error).__name__).warning(
                "软删除快速禁用索引超时，交由 delete_document_assets_task 异步清理"
            )

        await dispatch_delete_assets_task(doc_id, trace_id)

    async def _dispatch_ingest(
        self, doc_id: int, version: int, is_replace: bool, trace_id: str
    ) -> str:
        """提交流水后派发入库任务（支持 Celery 队列与本地进程内双模式），失败时登记目标版本状态。"""
        try:
            return await dispatch_ingest_task(doc_id, version, is_replace, trace_id)
        except Exception as error:  # noqa: BLE001 - 派发边界统一登记失败，避免任务长期停在 pending
            await self._mark_dispatch_failed(doc_id, version)
            logger.bind(doc_id=doc_id, version=version, error_type=type(error).__name__).error(
                "无法确认入库任务已派发"
            )
            raise BusinessError(ErrorCode.INTERNAL_ERROR, "入库任务派发失败") from None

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
            .where(KbDocumentVersion.doc_id == doc_id)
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
        status, expiring_soon, remaining = _compute_effective_status(
            doc.is_enabled, doc.valid_from, doc.valid_to, today
        )
        return DocumentDetailResp(
            **{field: getattr(doc, field) for field in _UPLOAD_FIELDS},
            latest_version=latest.version,
            latest_version_status=latest.status,
            effective_status=status,
            days_to_expire=remaining,
            expiring_soon=expiring_soon,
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

    async def get_graph_preview(
        self, doc_id: int, version: int | None, limit: int = 200
    ) -> DocumentGraphResp:
        """直查 Neo4j 返回指定文档版本的实体与关系子图预览。"""
        doc = await self._document(doc_id)
        record = await self._version(doc_id, version or doc.current_version)
        nodes: dict[str, DocumentGraphNode] = {}
        edges: list[DocumentGraphEdge] = []
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (s:TravelEntity)-[r]->(t:TravelEntity)
                WHERE r.doc_id = $doc_id AND r.version = $version
                RETURN s.uid AS src_uid, s.name AS src_name, s.label AS src_label,
                       type(r) AS rel_type, r.desc AS rel_desc, r.is_enabled AS is_enabled,
                       t.uid AS dst_uid, t.name AS dst_name, t.label AS dst_label
                LIMIT $limit
                """,
                doc_id=doc_id,
                version=record.version,
                limit=limit,
            )
            async for row in result:
                nodes.setdefault(
                    row["src_uid"],
                    DocumentGraphNode(
                        uid=row["src_uid"], name=row["src_name"], label=row["src_label"]
                    ),
                )
                nodes.setdefault(
                    row["dst_uid"],
                    DocumentGraphNode(
                        uid=row["dst_uid"], name=row["dst_name"], label=row["dst_label"]
                    ),
                )
                edges.append(
                    DocumentGraphEdge(
                        source=row["src_uid"],
                        target=row["dst_uid"],
                        type=row["rel_type"],
                        desc=row["rel_desc"] or "",
                        is_enabled=bool(row["is_enabled"]),
                    )
                )
        return DocumentGraphResp(
            doc_id=doc_id,
            version=record.version,
            nodes=list(nodes.values()),
            edges=edges,
        )

    async def list_versions(self, doc_id: int) -> list[DocumentVersionItem]:
        """返回指定文档全部历史版本流水（按版本号倒序），附带上传人姓名。"""
        await self._document(doc_id)
        rows = list(
            await self.db.scalars(
                select(KbDocumentVersion)
                .where(KbDocumentVersion.doc_id == doc_id)
                .order_by(desc(KbDocumentVersion.version))
            )
        )
        user_ids = {row.created_by for row in rows}
        names = (
            dict(
                (
                    await self.db.execute(
                        select(SysUser.id, SysUser.display_name).where(SysUser.id.in_(user_ids))
                    )
                ).all()
            )
            if user_ids
            else {}
        )
        return [
            DocumentVersionItem(
                version=row.version,
                file_name=row.file_name,
                status=row.status,
                chunk_count=row.chunk_count,
                entity_count=row.entity_count,
                image_count=row.image_count,
                error_msg=row.error_msg,
                created_by_name=names.get(row.created_by),
                created_at=row.created_at.replace(tzinfo=_SHANGHAI),
            )
            for row in rows
        ]

    async def prepare_download(
        self, doc_id: int, file_type: Literal["raw", "md"], version: int | None
    ) -> tuple[str, str, str, str]:
        """校验并返回下载所需的 `(bucket, object_key, download_filename, media_type)`。"""
        doc = await self._document(doc_id)
        record = await self._version(doc_id, version or doc.current_version)
        if file_type == "md":
            if not record.md_object_key:
                raise BusinessError(ErrorCode.NOT_FOUND, "标准 Markdown 尚未生成")
            bucket = self.settings.MINIO_BUCKET_MD
            key = record.md_object_key
            stem = PureWindowsPath(record.file_name).stem or f"doc_{doc_id}"
            filename = f"{stem}_v{record.version}.md"
            media_type = "text/markdown; charset=utf-8"
        else:
            bucket = self.settings.MINIO_BUCKET_RAW
            key = record.minio_object_key
            filename = record.file_name
            ext = PureWindowsPath(record.file_name).suffix.lower().lstrip(".")
            media_type = _MIME_BY_EXT.get(ext, "application/octet-stream")

        try:
            await asyncio.to_thread(get_minio_client().stat_object, bucket, key)
        except S3Error as error:
            if error.code in {"NoSuchKey", "NoSuchObject"}:
                raise BusinessError(ErrorCode.NOT_FOUND, "文件对象不存在") from None
            raise
        return bucket, key, filename, media_type
