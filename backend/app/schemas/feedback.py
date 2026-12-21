"""M08 自反馈与知识缺口看板 Pydantic Schema 模块。

所属模块：M08 自反馈与知识缺口（Schema 层，对应 docs/specs/M08 §3 & §4.1）
核心职责：
    - 定义 5 个固定点踩原因标签枚举与中文映射，校验 `rating="down"` 时 `reason_tags` 必填。
    - 定义反馈提交、统计看板、知识缺口 Top-N、分页明细、不可变审计详情与处理流转 DTO。
核心对外导出：
    - `REASON_TAG_LABELS`
    - `FeedbackSubmitReq` / `FeedbackSubmitResp`
    - `ReasonDistributionItem` / `KnowledgeGapItem` / `FeedbackStatsResp`
    - `FeedbackListItem` / `FeedbackDetailResp` / `FeedbackHandleReq` / `FeedbackHandleResp`
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

RatingLiteral = Literal["up", "down"]
FeedbackStatusLiteral = Literal["pending", "resolved", "ignored"]
ReasonTagLiteral = Literal["outdated", "irrelevant", "missing_info", "wrong_citation", "other"]

REASON_TAG_LABELS: dict[str, str] = {
    "missing_info": "缺少相关资料",
    "outdated": "信息过时",
    "irrelevant": "答非所问",
    "wrong_citation": "引用来源有误",
    "other": "其他",
}


class FeedbackSubmitReq(BaseModel):
    """C/B 双端提交或修改反馈请求体。"""

    message_id: str = Field(..., min_length=1, max_length=64)
    rating: RatingLiteral
    reason_tags: list[ReasonTagLiteral] | None = None
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def strip_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) > 1000:
            raise ValueError("补充说明不能超过 1000 字符")
        return cleaned or None

    @model_validator(mode="after")
    def validate_rating_rules(self) -> "FeedbackSubmitReq":
        """落实 M08 §4.2：点踩必选至少 1 个原因标签并去重；点赞强制清空原因与说明。"""
        if self.rating == "down":
            if not self.reason_tags:
                raise ValueError("点踩时必须至少选择一个原因标签")
            # 保序去重
            self.reason_tags = list(dict.fromkeys(self.reason_tags))
        else:
            self.reason_tags = None
            self.comment = None
        return self


class FeedbackSubmitResp(BaseModel):
    """反馈提交/修改成功响应体。"""

    id: int
    message_id: str
    rating: RatingLiteral
    reason_tags: list[str] | None = None
    comment: str | None = None
    status: FeedbackStatusLiteral
    updated_at: datetime


class ReasonDistributionItem(BaseModel):
    """点踩原因分布单条统计。"""

    tag: str
    label: str
    count: int
    ratio: float


class KnowledgeGapItem(BaseModel):
    """知识缺口榜单单条主题聚合项。"""

    topic_query: str
    hit_count: int
    web_trigger_count: int
    miss_count: int
    down_count: int
    sample_message_id: str
    last_asked_at: datetime


class FeedbackStatsResp(BaseModel):
    """B 端反馈统计概览与知识缺口 Top-N 响应体（M08 §3.3）。"""

    days: int
    total_qa_count: int
    feedback_count: int
    up_count: int
    down_count: int
    pending_down_count: int
    up_rate: float
    down_rate: float
    web_search_ratio: float
    reason_distribution: list[ReasonDistributionItem]
    source_distribution: dict[str, int]
    knowledge_gaps: list[KnowledgeGapItem]


class RelatedDocBrief(BaseModel):
    """明细列表中关联文档的简要状态。"""

    doc_id: int
    title: str
    is_deleted: bool


class FeedbackListItem(BaseModel):
    """B 端反馈明细列表单项（含批量回填的原问题摘要与关联文档）。"""

    id: int
    session_id: str
    message_id: str
    client_type: str
    user_id: int | None = None
    rating: str
    reason_tags: list[str] | None = None
    comment: str | None = None
    status: str
    source_type: str | None = None
    handler_id: int | None = None
    handle_note: str | None = None
    handled_at: datetime | None = None
    created_at: datetime
    user_query_preview: str = ""
    related_docs: list[RelatedDocBrief] = Field(default_factory=list)


class RelatedDocStatusItem(BaseModel):
    """反馈详情页中关联文档的实时状态（供 B 端一键跳转编辑或补录）。"""

    doc_id: int
    title: str
    current_version: int
    is_enabled: bool
    is_deleted: bool
    is_expired: bool


class FeedbackDetailResp(BaseModel):
    """B 端反馈详情与原对话不可变审计溯源响应体（M08 §3.5）。"""

    feedback: dict[str, Any]
    conversation_snapshot: dict[str, Any]
    related_docs_status: list[RelatedDocStatusItem]


class FeedbackHandleReq(BaseModel):
    """B 端反馈处理状态流转请求体。"""

    status: FeedbackStatusLiteral
    handle_note: str | None = Field(default=None, max_length=500)

    @field_validator("handle_note")
    @classmethod
    def strip_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class FeedbackHandleResp(BaseModel):
    """B 端反馈处理状态流转响应体。"""

    id: int
    status: str
    handler_id: int | None = None
    handle_note: str | None = None
    handled_at: datetime | None = None
