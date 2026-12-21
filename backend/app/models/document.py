"""知识库文档、版本流水与文档内嵌图片 ORM 模型模块。

所属模块：Phase 0 公共基础（支撑 M03 文档管理、M04 入库流水线、M05 实时核验与 M07 图片代理，
对应 docs/specs/00 第 4.1 节、红线 1 与红线 3 / D1）。
核心职责：
- 定义可见性枚举 `VISIBILITY_ENUM`（`public` / `internal`）。
- 映射 `kb_document`（文档权威主表，MySQL 事务提交为版本切换唯一生效点）。
- 映射 `kb_document_version`（多版本入库流水，支撑零真空替换与旧版异步清理）。
- 映射 `kb_document_image`（文档抽取图片元数据，支撑 Private Bucket 鉴权代理）。
核心对外导出：
- `VISIBILITY_ENUM`、`KbDocument`、`KbDocumentVersion`、`KbDocumentImage`
"""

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
    """知识库文档主表 ORM 模型（`kb_document`）。

    作为全系统文档权限、有效期、启停状态与 `current_version` 的唯一权威数据源（P0-01/02、D1）：
    - 在线检索精排/生成前必须批量回查本表核验 `(id, current_version)`、`is_deleted=0`、
      `is_enabled=1`、`parse_status='ready'`、可见性与有效期。
    - 版本替换时，在同一 MySQL 事务中更新 `current_version` 与版本状态作为原子生效点。
    """

    __tablename__ = "kb_document"
    __table_args__ = (
        # 覆盖 B 端列表筛选与在线权限/状态复核的高频联合索引
        Index("idx_filter", "is_deleted", "is_enabled", "visibility", "category", "destination_path"),
        # 供 Celery Beat 定时巡检过期文档使用
        Index("idx_valid_to", "valid_to"),
        Index("idx_parse_status", "parse_status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    destination_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 冗余规范路径，避免高频检索核验与元数据同步时关联 dict_destination 表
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
    """知识库文档版本记录表 ORM 模型（`kb_document_version`）。

    记录每次上传或覆盖解析的独立版本快照、SHA-256 摘要及切片/实体/图片统计；
    `maintenance_queue` 清理旧版本向量与图谱前，必须复核目标版本 `status='archived'`
    且不等于主表 `current_version`（红线 3 / D1）。
    """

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
    """知识库文档抽取图片元数据表 ORM 模型（`kb_document_image`）。

    记录从 `.docx`/`.pdf` 回调抽取并直传 MinIO `kb-images`（Private Bucket）的图片映射；
    M07 图片鉴权代理通过 `image_key` 关联主表校验版本、启停与有效期，并取图片与文档最严可见性（D4）。
    """

    __tablename__ = "kb_document_image"
    # 按文档与版本联合索引，便于版本切换/归档后批量清理或元数据变更时同步 visibility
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
