"""SQLAlchemy 2.0 ORM 声明式基类模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 4.1 节 MySQL 表结构规范）。
核心职责：
- 定义全项目统一的 ORM 声明式基类 `Base`，汇总所有业务表 `MetaData` 供 Alembic
  自动迁移脚本与异步引擎共享。
核心对外导出：
- `Base`
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """SQLAlchemy 2.0 ORM 声明式基类。

    所有 MySQL 业务表模型均须继承此类，以便在 `app.models.__init__` 导入后自动注册到
    `Base.metadata` 中，供 Alembic 迁移与测试建表统一发现。
    """
