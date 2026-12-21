"""M03 B 端知识库文档管理路由模块（全部 15 个 REST 接口）。

所属模块：M03 知识库文档管理（API 路由层）
核心职责：
    暴露 `/api/v1/b/documents/*` 全部 15 个端点：单文件/批量上传、多维筛选列表、
    文档详情、标准 Markdown/切片/图片/图谱预览、版本历史、文件下载、上传新版本、
    元数据热编辑、启停切换、失败重试与软删除。
核心对外导出：
    - `router`: 挂载至 `api_v1_router` 的 B 端文档管理路由器
"""

from datetime import date
import json
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Path, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_b_context, get_db, require_roles
from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import ApiResponse, PageData, ok
from app.db.minio import iter_object_chunks
from app.schemas.auth import RequestContext
from app.schemas.document import (
    BatchUploadResp,
    Category,
    DocumentChunkItem,
    DocumentDetailResp,
    DocumentGraphResp,
    DocumentImageItem,
    DocumentListItem,
    DocumentMarkdownResp,
    DocumentRetryReq,
    DocumentStatusPatchReq,
    DocumentUpdateReq,
    DocumentUploadMeta,
    DocumentUploadResp,
    DocumentVersionItem,
    EffectiveStatus,
    ParseStatus,
    Visibility,
)
from app.services.document_service import DocumentService

router = APIRouter(prefix="/b/documents", tags=["B端-知识库管理"])
Db = Annotated[AsyncSession, Depends(get_db)]
Writer = Annotated[RequestContext, Depends(require_roles("admin", "editor"))]
DocumentId = Annotated[int, Path(gt=0)]
Version = Annotated[int | None, Query(gt=0)]
_b_auth = [Depends(get_b_context)]


def _parse_upload_meta(
    destination_id: int,
    category: Category,
    visibility: Visibility,
    title: str | None,
    valid_from: date | None,
    valid_to: date | None,
    tags: str | None,
    remark: str | None,
) -> DocumentUploadMeta:
    """解析并校验表单上传元数据（含 JSON 字符串格式的 `tags`）。"""
    try:
        tag_values = json.loads(tags) if tags is not None else None
        if tags is not None and not isinstance(tag_values, list):
            raise ValueError("tags 不是数组")
        return DocumentUploadMeta(
            destination_id=destination_id,
            category=category,
            visibility=visibility,
            title=title,
            valid_from=valid_from,
            valid_to=valid_to,
            tags=tag_values,
            remark=remark,
        )
    except (ValidationError, ValueError, RecursionError):
        raise BusinessError(
            ErrorCode.VALIDATION_ERROR, "tags 必须为合法的 JSON 字符串数组"
        ) from None


@router.post("", response_model=ApiResponse[DocumentUploadResp])
async def upload_document(
    db: Db,
    ctx: Writer,
    file: Annotated[UploadFile, File()],
    destination_id: Annotated[int, Form(gt=0)],
    category: Annotated[Category, Form()],
    visibility: Annotated[Visibility, Form()],
    title: Annotated[str | None, Form(min_length=1, max_length=200)] = None,
    valid_from: Annotated[date | None, Form()] = None,
    valid_to: Annotated[date | None, Form()] = None,
    tags: Annotated[str | None, Form()] = None,
    remark: Annotated[str | None, Form(max_length=500)] = None,
):
    """由 admin/editor 上传首版文档（支持 pdf/docx/md/txt），返回已归档记录与任务 ID。"""
    meta = _parse_upload_meta(
        destination_id, category, visibility, title, valid_from, valid_to, tags, remark
    )
    return ok(
        await DocumentService(db).upload_single(file, meta, ctx.user_id, ctx.ip, ctx.trace_id)
    )


@router.post("/batch", response_model=ApiResponse[BatchUploadResp])
async def upload_documents_batch(
    db: Db,
    ctx: Writer,
    files: Annotated[list[UploadFile], File()],
    destination_id: Annotated[int, Form(gt=0)],
    category: Annotated[Category, Form()],
    visibility: Annotated[Visibility, Form()],
    valid_from: Annotated[date | None, Form()] = None,
    valid_to: Annotated[date | None, Form()] = None,
    tags: Annotated[str | None, Form()] = None,
    remark: Annotated[str | None, Form(max_length=500)] = None,
):
    """由 admin/editor 批量上传（最多 20 个文件），支持部分成功并逐项返回结果。"""
    meta = _parse_upload_meta(
        destination_id, category, visibility, None, valid_from, valid_to, tags, remark
    )
    return ok(
        await DocumentService(db).upload_batch(files, meta, ctx.user_id, ctx.ip, ctx.trace_id)
    )


@router.get("", dependencies=_b_auth, response_model=ApiResponse[PageData[DocumentListItem]])
async def list_documents(
    db: Db,
    destination_path: str | None = None,
    category: Category | None = None,
    visibility: Visibility | None = None,
    effective_status: EffectiveStatus | None = None,
    parse_status: ParseStatus | None = None,
    expiring_only: bool = False,
    keyword: str | None = None,
    sort_by: Literal["updated_at", "created_at", "valid_to"] = "updated_at",
    sort_order: Literal["asc", "desc"] = "desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """多维筛选分页查询知识库文档列表（含临期 ≤7 天高亮字段）。"""
    return ok(
        await DocumentService(db).list_documents(
            destination_path=destination_path,
            category=category,
            visibility=visibility,
            effective_status=effective_status,
            parse_status=parse_status,
            expiring_only=expiring_only,
            keyword=keyword,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        )
    )


@router.get("/{doc_id}", dependencies=_b_auth, response_model=ApiResponse[DocumentDetailResp])
async def get_document(doc_id: DocumentId, db: Db):
    """由已鉴权 B 端用户查看当前解析状态、版本统计及有效期。"""
    return ok(await DocumentService(db).get_detail(doc_id))


@router.get(
    "/{doc_id}/markdown", dependencies=_b_auth, response_model=ApiResponse[DocumentMarkdownResp]
)
async def get_document_markdown(doc_id: DocumentId, db: Db, version: Version = None):
    """由已鉴权 B 端用户读取当前或指定版本的标准 Markdown。"""
    return ok(await DocumentService(db).get_markdown_preview(doc_id, version))


@router.get(
    "/{doc_id}/chunks",
    dependencies=_b_auth,
    response_model=ApiResponse[PageData[DocumentChunkItem]],
)
async def list_document_chunks(
    doc_id: DocumentId,
    db: Db,
    version: Version = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """由已鉴权 B 端用户分页查看指定版本的 Milvus 切片。"""
    return ok(await DocumentService(db).list_chunks(doc_id, version, page, page_size))


@router.get(
    "/{doc_id}/images", dependencies=_b_auth, response_model=ApiResponse[list[DocumentImageItem]]
)
async def list_document_images(doc_id: DocumentId, db: Db, version: Version = None):
    """由已鉴权 B 端用户读取指定版本的图片列表和代理链接。"""
    return ok(await DocumentService(db).list_images(doc_id, version))


@router.get("/{doc_id}/graph", dependencies=_b_auth, response_model=ApiResponse[DocumentGraphResp])
async def get_document_graph(
    doc_id: DocumentId,
    db: Db,
    version: Version = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
):
    """由已鉴权 B 端用户预览指定版本抽取入 Neo4j 的实体与关系子图。"""
    return ok(await DocumentService(db).get_graph_preview(doc_id, version, limit))


@router.get(
    "/{doc_id}/versions",
    dependencies=_b_auth,
    response_model=ApiResponse[list[DocumentVersionItem]],
)
async def list_document_versions(doc_id: DocumentId, db: Db):
    """由已鉴权 B 端用户查看文档全部历史版本流水。"""
    return ok(await DocumentService(db).list_versions(doc_id))


@router.get("/{doc_id}/download", dependencies=_b_auth)
async def download_document_file(
    doc_id: DocumentId,
    db: Db,
    file_type: Annotated[Literal["raw", "md"], Query(alias="type")],
    version: Version = None,
):
    """流式下载指定版本的原始文件或标准 Markdown 文件。"""
    bucket, key, filename, media_type = await DocumentService(db).prepare_download(
        doc_id, file_type, version
    )
    encoded_name = quote(filename)
    return StreamingResponse(
        iter_object_chunks(bucket, key),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
    )


@router.post("/{doc_id}/versions", response_model=ApiResponse[DocumentVersionItem])
async def upload_document_version(
    doc_id: DocumentId,
    db: Db,
    ctx: Writer,
    file: Annotated[UploadFile, File()],
    remark: Annotated[str | None, Form(max_length=500)] = None,
):
    """由 admin/editor 上传替换文件，返回待处理版本，旧版继续服务至 Worker 提交。"""
    return ok(
        await DocumentService(db).upload_new_version(
            doc_id,
            file,
            remark,
            ctx.user_id,
            ctx.ip,
            ctx.trace_id,
        )
    )


@router.put("/{doc_id}", response_model=ApiResponse[DocumentDetailResp])
async def update_document_metadata(
    doc_id: DocumentId,
    body: DocumentUpdateReq,
    db: Db,
    ctx: Writer,
):
    """由 admin/editor 热编辑文档元数据（零重向量化实时同步多库）。"""
    return ok(
        await DocumentService(db).update_metadata(doc_id, body, ctx.user_id, ctx.ip, ctx.trace_id)
    )


@router.patch("/{doc_id}/status", response_model=ApiResponse[DocumentDetailResp])
async def toggle_document_status(
    doc_id: DocumentId,
    body: DocumentStatusPatchReq,
    db: Db,
    ctx: Writer,
):
    """由 admin/editor 启用或禁用文档并实时同步检索端。"""
    return ok(
        await DocumentService(db).toggle_status(
            doc_id, body.is_enabled, ctx.user_id, ctx.ip, ctx.trace_id
        )
    )


@router.post("/{doc_id}/retry", response_model=ApiResponse[DocumentVersionItem])
async def retry_document_ingest(
    doc_id: DocumentId,
    db: Db,
    ctx: Writer,
    body: DocumentRetryReq | None = None,
):
    """由 admin/editor 对解析失败的版本重新派发入库任务。"""
    target_version = body.version if body else None
    return ok(
        await DocumentService(db).retry_ingest(
            doc_id, target_version, ctx.user_id, ctx.ip, ctx.trace_id
        )
    )


@router.delete("/{doc_id}", response_model=ApiResponse[None])
async def delete_document(
    doc_id: DocumentId,
    db: Db,
    ctx: Writer,
):
    """由 admin/editor 软删除文档并触发五库资产级联清理。"""
    await DocumentService(db).soft_delete(doc_id, ctx.user_id, ctx.ip, ctx.trace_id)
    return ok(None)
