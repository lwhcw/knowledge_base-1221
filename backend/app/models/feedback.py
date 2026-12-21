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
    __tablename__ = "qa_feedback"
    __table_args__ = (
        UniqueConstraint("message_id", "client_type", name="uk_msg_client"),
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
