"""M06 会话与记忆 DTO 模块，覆盖双端会话 CRUD、历史消息与溯源详情响应结构。

所属模块：M06 会话与记忆（Schema 层）
核心职责：
    定义 C/B 端会话创建、重命名、分页消息、引用卡片（含 D3 失效占位）与溯源详情 DTO。
核心对外导出：
    - `SessionCreateReq`、`SessionPatchReq`、`SessionItemResp`
    - `SessionClearResp`、`SessionDeleteResp`
    - `MessageItemResp`、`CitationDetailResp`
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.document import Category


class SessionCreateReq(BaseModel):
    """新建会话请求体（可选预填默认目的地与品类筛选）。"""

    default_destination_path: str | None = Field(default=None, max_length=255)
    default_category: Category | None = None


class SessionPatchReq(BaseModel):
    """重命名会话或更新默认筛选条件请求体。"""

    title: str | None = Field(default=None, min_length=1, max_length=50)
    default_destination_path: str | None = Field(default=None, max_length=255)
    default_category: Category | None = None


class SessionItemResp(BaseModel):
    """会话列表与详情响应模型。"""

    session_id: str
    title: str
    default_destination_path: str | None = None
    default_category: Category | None = None
    message_count: int = 0
    created_at: datetime
    updated_at: datetime


class SessionClearResp(BaseModel):
    """清空会话响应模型（仅写 cleared_at，不物理删历史证据）。"""

    session_id: str
    cleared: bool = True


class SessionDeleteResp(BaseModel):
    """软删除会话响应模型。"""

    session_id: str
    deleted: bool = True


class MessageItemResp(BaseModel):
    """普通历史页单条消息响应（D3 保留正文，引用卡片经实时权限/时效核验）。"""

    message_id: str
    session_id: str
    role: Literal["user", "assistant"]
    content: str
    effective_scope: list[str] | None = None
    intent: str | None = None
    source_type: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    graph_context: list[dict[str, Any]] = Field(default_factory=list)
    self_check_passed: bool | None = None
    verification_warning: str | None = None
    latency_ms: int | None = None
    created_at: datetime


class CitationDetailResp(BaseModel):
    """普通溯源详情二次核验响应模型。"""

    message_id: str
    index: int
    source: str
    doc_id: int | None = None
    version: int | None = None
    doc_title: str | None = None
    visibility: str | None = None
    category: str | None = None
    destination_path: str | None = None
    section_title: str | None = None
    snippet: str | None = None
    image_keys: list[str] = Field(default_factory=list)
    url: str | None = None
    domain: str | None = None
