"""M03 文档管理 DTO 模块，覆盖全部 15 个 REST 接口的请求校验与响应结构。

所属模块：M03 知识库文档管理（Schema 层）
核心职责：
    定义单文件/批量上传、多维筛选列表、文档详情、Markdown/切片/图片/图谱预览、
    版本历史、元数据热编辑、启停切换及失败重试的 Pydantic v2 模型。
核心对外导出：
    - `DocumentUploadMeta`、`DocumentUploadResp`、`BatchUploadItemResult`、`BatchUploadResp`
    - `DocumentListItem`、`DocumentDetailResp`、`DocumentVersionItem`
    - `DocumentMarkdownResp`、`DocumentChunkItem`、`DocumentImageItem`
    - `DocumentGraphNode`、`DocumentGraphEdge`、`DocumentGraphResp`
    - `DocumentUpdateReq`、`DocumentStatusPatchReq`、`DocumentRetryReq`
"""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

Category = Literal["traffic", "scenic", "route", "food", "hotel"]
Visibility = Literal["public", "internal"]
ParseStatus = Literal["pending", "processing", "ready", "failed"]
VersionStatus = Literal["pending", "processing", "active", "archived", "failed"]
EffectiveStatus = Literal["active", "scheduled", "expired", "disabled"]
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


class BatchUploadItemResult(BaseModel):
    """批量上传中单个文件的入队结果（支持部分成功）。"""

    file_name: str
    success: bool
    doc_id: int | None = None
    task_id: str | None = None
    error_code: int = 0
    error_msg: str | None = None


class BatchUploadResp(BaseModel):
    """批量上传聚合响应，保证 `total == succeeded + failed == len(results)`。"""

    total: int
    succeeded: int
    failed: int
    results: list[BatchUploadItemResult]


class DocumentListItem(BaseModel):
    """文档列表项，包含动态计算的生效状态、临期高亮与当前版本资产统计。"""

    id: int
    title: str
    destination_id: int
    destination_path: str
    category: Category
    tags: list[Tag] | None
    visibility: Visibility
    valid_from: date
    valid_to: date | None
    effective_status: EffectiveStatus
    expiring_soon: bool
    days_to_expire: int | None
    current_version: int
    latest_version: int
    latest_version_status: VersionStatus
    file_ext: str
    file_size: int
    parse_status: ParseStatus
    is_enabled: bool
    chunk_count: int
    entity_count: int
    image_count: int
    updated_by_name: str | None
    updated_at: datetime


class DocumentDetailResp(DocumentListItem):
    """按 M03 详情契约返回当前版本和最后上传版本的状态、存储键及元数据同步状态。"""

    remark: str | None
    error_msg: str | None
    minio_object_key: str
    md_object_key: str | None
    created_by_name: str | None
    created_at: datetime
    sync_status: Literal["synced", "pending_compensation", "not_required"] | None = None


class DocumentVersionItem(BaseModel):
    """返回版本流水状态、资产统计，以及上传时的任务 ID 和同内容提示。"""

    version: int
    file_name: str
    status: VersionStatus
    chunk_count: int = 0
    entity_count: int = 0
    image_count: int = 0
    error_msg: str | None = None
    created_by_name: str | None = None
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


class DocumentGraphNode(BaseModel):
    """图谱预览节点。"""

    uid: str
    name: str
    label: str


class DocumentGraphEdge(BaseModel):
    """图谱预览关系边。"""

    source: str
    target: str
    type: str
    desc: str
    is_enabled: bool


class DocumentGraphResp(BaseModel):
    """返回指定文档版本抽取入 Neo4j 的实体与关系子图。"""

    doc_id: int
    version: int
    nodes: list[DocumentGraphNode]
    edges: list[DocumentGraphEdge]


class DocumentUpdateReq(BaseModel):
    """元数据热编辑请求体（无需重新向量化）。"""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    destination_id: int | None = Field(default=None, gt=0)
    category: Category | None = None
    tags: list[Tag] | None = Field(default=None, max_length=10)
    visibility: Visibility | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    clear_valid_to: bool = Field(default=False, description="为 true 时将失效日期清空为长期有效")
    remark: str | None = Field(default=None, max_length=500)


class DocumentStatusPatchReq(BaseModel):
    """启用 / 禁用文档请求体。"""

    is_enabled: bool


class DocumentRetryReq(BaseModel):
    """失败重试入库请求体（version 缺省时自动选择最新失败版本）。"""

    version: int | None = Field(default=None, gt=0)
