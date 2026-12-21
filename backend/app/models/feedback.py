"""问答自反馈与知识缺口处理 ORM 模型模块。

所属模块：Phase 0 公共基础（支撑 M08 自反馈与缺口看板，对应 docs/specs/00 第 4.1 节）。
核心职责：
- 映射 MySQL `qa_feedback` 表，记录 C/B 双端用户对问答消息的点赞/点踩、原因标签、
  关联来源文档 ID 与运营闭环处理状态。
- 与 MongoDB `chat_messages` 配合，确保用户清空会话（仅写 `cleared_at`）后，
  B 端反馈审计仍可完整溯源原始问答与引用快照。
核心对外导出：
- `QaFeedback`
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    Index,
    JSON,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class QaFeedback(Base):
    """问答反馈表 ORM 模型（`qa_feedback`）。

    通过 `(message_id, client_type)` 唯一约束实现同一条回答在单端内的幂等评价（可覆盖更新）；
    `related_doc_ids` 与 `source_type` 冗余保存回答时的来源归因，供知识缺口看板统计分析。
    """

    __tablename__ = "qa_feedback"
    __table_args__ = (
        # 单条消息在同一端仅保留一条反馈记录，支持用户重复提交时幂等更新而非产生脏数据
        UniqueConstraint("message_id", "client_type", name="uk_msg_client"),
        # 覆盖 B 端反馈看板按处理状态、踩/赞类型及时间倒序筛选的高频查询
        Index("idx_status_rating", "status", "rating", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    client_type: Mapped[str] = mapped_column(Enum("c_end", "b_end", name="fb_client_type"), nullable=False)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rating: Mapped[str] = mapped_column(Enum("up", "down", name="fb_rating"), nullable=False)
    reason_tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    status: Mapped[str] = mapped_column(
        Enum("pending", "resolved", "ignored", name="fb_status"),
        nullable=False,
        default="pending",
    )
    related_doc_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    source_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    handler_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handle_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
