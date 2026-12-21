"""M03 文档管理 DTO，导出文档表单、上传响应、版本、详情、图片与切片模型。"""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

Category = Literal["traffic", "scenic", "route", "food", "hotel"]
Visibility = Literal["public", "internal"]
ParseStatus = Literal["pending", "processing", "ready", "failed"]
VersionStatus = Literal["pending", "processing", "active", "archived", "failed"]
Tag = Annotated[str, StringConstraints(max_length=32)]


class DocumentUploadMeta(BaseModel):
    """校验上传元数据，业务服务接着校验日期顺序和目的地字典。"""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    destination_id: int = Field(gt=0)
    category: Category
    visibility: Visibility
    valid_from: date | None = None
    valid_to: date | None = None
    tags: list[Tag] | None = Field(default=None, max_length=10)
    remark: str | None = Field(default=None, max_length=500)


class DocumentUploadResp(BaseModel):
    """返回首次上传已提交的元数据和派发的 Celery 任务 ID。"""

    id: int
    title: str
    destination_id: int
    destination_path: str
    category: Category
    tags: list[Tag] | None
    visibility: Visibility
    valid_from: date
    valid_to: date | None
    current_version: int
    parse_status: ParseStatus
    is_enabled: bool
    task_id: str
    created_at: datetime


class DocumentDetailResp(BaseModel):
    """按 M03 详情契约返回当前版本和最后上传版本的状态及统计。"""

    id: int
    title: str
    destination_id: int
    destination_path: str
    category: Category
    tags: list[Tag] | None
    visibility: Visibility
    valid_from: date
    valid_to: date | None
    current_version: int
    latest_version: int
    latest_version_status: VersionStatus
    parse_status: ParseStatus
    is_enabled: bool
    effective_status: Literal["active", "scheduled", "expired", "disabled"]
    expiring_soon: bool
    days_to_expire: int | None
    file_ext: str
    file_size: int
    chunk_count: int
    entity_count: int
    image_count: int
    updated_by_name: str | None
    updated_at: datetime
    remark: str | None
    error_msg: str | None
    minio_object_key: str
    md_object_key: str | None
    created_by_name: str | None
    created_at: datetime


class DocumentVersionItem(BaseModel):
    """返回版本流水状态、资产统计，以及上传时的任务 ID 和同内容提示。"""

    version: int
    file_name: str
    status: VersionStatus
    chunk_count: int = 0
    entity_count: int = 0
    image_count: int = 0
    error_msg: str | None = None
    created_at: datetime
    task_id: str | None = None
    warning: str | None = None


class DocumentMarkdownResp(BaseModel):
    """返回当前或所选版本的标准 Markdown 与授权图片代理映射。"""

    doc_id: int
    version: int
    content: str
    truncated: bool
    image_url_map: dict[str, str]


class DocumentChunkItem(BaseModel):
    """返回单条切片预览、原文长度和索引启停状态。"""

    chunk_id: str
    section_title: str
    content: str
    image_keys: list[str]
    char_len: int
    is_enabled: bool


class DocumentImageItem(BaseModel):
    """返回版本内的图片元数据与统一鉴权代理地址。"""

    image_key: str
    mime_type: str
    visibility: Visibility
    caption_hint: str | None
    url: str
