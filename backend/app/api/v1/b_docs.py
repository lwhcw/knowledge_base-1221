"""M03 文档管理路由，导出 B 端单文件上传、版本替换与详情预览。"""

import json
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Path, Query, UploadFile
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_b_context, get_db, require_roles
from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import ApiResponse, PageData, ok
from app.schemas.auth import RequestContext
from app.schemas.document import (
    Category,
    DocumentChunkItem,
    DocumentDetailResp,
    DocumentImageItem,
    DocumentMarkdownResp,
    DocumentUploadMeta,
    DocumentUploadResp,
    DocumentVersionItem,
    Visibility,
)
from app.services.document_service import DocumentService

router = APIRouter(prefix="/b/documents", tags=["B端-知识库管理"])
Db = Annotated[AsyncSession, Depends(get_db)]
Writer = Annotated[RequestContext, Depends(require_roles("admin", "editor"))]
DocumentId = Annotated[int, Path(gt=0)]
Version = Annotated[int | None, Query(gt=0)]
_b_auth = [Depends(get_b_context)]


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
    """由 admin/editor 上传首版文档，返回已归档记录与 Celery 任务 ID。"""
    try:
        tag_values = json.loads(tags) if tags is not None else None
        if tags is not None and not isinstance(tag_values, list):
            raise ValueError("tags 不是数组")
        meta = DocumentUploadMeta(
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
    return ok(
        await DocumentService(db).upload_single(file, meta, ctx.user_id, ctx.ip, ctx.trace_id)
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
