"""ORM 模型统一聚合导出包。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 4.1 节）。
核心职责：
- 集中导入并重导出全部 MySQL SQLAlchemy 2.0 ORM 模型，确保 Alembic `env.py` 或测试脚本
  仅需导入 `app.models` 即可将所有表结构完整注册到 `Base.metadata`，避免遗漏建表或迁移检测。
核心对外导出：
- `Base`、`SysUser`、`SysAuditLog`、`DictDestination`、`DictCategoryTag`、
  `KbDocument`、`KbDocumentVersion`、`KbDocumentImage`、`QaFeedback`
"""

from app.models.base import Base
from app.models.dictionary import DictCategoryTag, DictDestination
from app.models.document import KbDocument, KbDocumentImage, KbDocumentVersion
from app.models.feedback import QaFeedback
from app.models.user import SysAuditLog, SysUser

__all__ = [
    "Base",
    "SysUser",
    "SysAuditLog",
    "DictDestination",
    "DictCategoryTag",
    "KbDocument",
    "KbDocumentVersion",
    "KbDocumentImage",
    "QaFeedback",
]
