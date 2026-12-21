from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Computed,
    DateTime,
    Enum,
    Index,
    Integer,
    JSON,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

CATEGORY_ENUM = Enum("traffic", "scenic", "route", "food", "hotel", name="kb_category")


class DictDestination(Base):
    __tablename__ = "dict_destination"
    __table_args__ = (
        UniqueConstraint("parent_id_norm", "name", name="uk_parent_norm_name"),
        Index("idx_path", "path"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="顶级为NULL")
    parent_id_norm: Mapped[int] = mapped_column(
        BigInteger,
        Computed("IFNULL(parent_id, 0)", persisted=True),
        nullable=False,
        comment="并发唯一性归一化列（规避NULL不判重）",
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(
        Enum("province", "city", "scenic", name="destination_level"),
        nullable=False,
    )
    path: Mapped[str] = mapped_column(String(255), nullable=False, comment="规范路径如 /云南/大理/大理古城")
    aliases: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="别名数组，供实体归一化")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_enabled: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class DictCategoryTag(Base):
    __tablename__ = "dict_category_tag"
    __table_args__ = (UniqueConstraint("category", "tag_name", name="uk_cat_tag"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(CATEGORY_ENUM, nullable=False)
    tag_name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_enabled: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
