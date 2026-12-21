"""业务字典（目的地树与品类标签）ORM 模型模块。

所属模块：Phase 0 公共基础（支撑 M02 业务字典与 M03/M05 筛选维度，对应 docs/specs/00 第 4.1 节）。
核心职责：
- 定义旅游业务五大固定品类枚举 `CATEGORY_ENUM`（交通、景点、线路、美食、酒店）。
- 映射 MySQL `dict_destination`（三级目的地树）与 `dict_category_tag`（品类标签表）。
核心对外导出：
- `CATEGORY_ENUM`、`DictDestination`、`DictCategoryTag`
"""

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

# 锁定旅游业务五大品类枚举，供字典表与文档表复用以保证 DDL 枚举值一致
CATEGORY_ENUM = Enum("traffic", "scenic", "route", "food", "hotel", name="kb_category")


class DictDestination(Base):
    """目的地层级字典表 ORM 模型（`dict_destination`）。

    支持 `province -> city -> scenic` 三级树结构；通过规范化 `path`（如 `/云南/大理/大理古城`）
    支持前缀匹配检索，并通过 `aliases` 支撑图谱实体归一化与意图槽位识别。
    """

    __tablename__ = "dict_destination"
    __table_args__ = (
        # 使用持久化计算列 parent_id_norm 而非 parent_id 建唯一约束，
        # 规避 MySQL 中多个顶级节点 parent_id=NULL 无法被唯一索引判重的并发重名问题
        UniqueConstraint("parent_id_norm", "name", name="uk_parent_norm_name"),
        Index("idx_path", "path"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, comment="顶级为NULL")
    # MySQL STORED 生成列：将顶级 NULL 归一化为 0，确保 (parent_id_norm, name) 唯一约束对根节点同样生效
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
    """业务品类标签字典表 ORM 模型（`dict_category_tag`）。

    维护各固定品类下的可选业务标签，通过 `(category, tag_name)` 唯一约束防止重复录入。
    """

    __tablename__ = "dict_category_tag"
    __table_args__ = (UniqueConstraint("category", "tag_name", name="uk_cat_tag"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(CATEGORY_ENUM, nullable=False)
    tag_name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_enabled: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
