from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CHAR,
    Date,
    DateTime,
    Enum,
    Index,
    Integer,
    JSON,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.dictionary import CATEGORY_ENUM

VISIBILITY_ENUM = Enum("public", "internal", name="kb_visibility")


class KbDocument(Base):
    __tablename__ = "kb_document"
    __table_args__ = (
        Index("idx_filter", "is_deleted", "is_enabled", "visibility", "category", "destination_path"),
        Index("idx_valid_to", "valid_to"),
        Index("idx_parse_status", "parse_status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    destination_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    destination_path: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(CATEGORY_ENUM, nullable=False)
    tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    visibility: Mapped[str] = mapped_column(VISIBILITY_ENUM, nullable=False, default="public")
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True, comment="NULL表示长期有效")
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    minio_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    md_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_ext: Mapped[str] = mapped_column(String(16), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    parse_status: Mapped[str] = mapped_column(
        Enum("pending", "processing", "ready", "failed", name="doc_parse_status"),
        nullable=False,
        default="pending",
    )
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_enabled: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    remark: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class KbDocumentVersion(Base):
    __tablename__ = "kb_document_version"
    __table_args__ = (
        UniqueConstraint("doc_id", "version", name="uk_doc_ver"),
        Index("idx_doc_status", "doc_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    doc_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False, comment="SHA-256")
    minio_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    md_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    entity_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        Enum("pending", "processing", "active", "archived", "failed", name="doc_ver_status"),
        nullable=False,
        default="pending",
    )
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class KbDocumentImage(Base):
    __tablename__ = "kb_document_image"
    __table_args__ = (Index("idx_doc_ver", "doc_id", "version"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    doc_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    image_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    minio_object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    visibility: Mapped[str] = mapped_column(VISIBILITY_ENUM, nullable=False)
    caption_hint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_deleted: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
