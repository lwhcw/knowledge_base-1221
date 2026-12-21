"""B 端员工账号与系统审计日志 ORM 模型模块。

所属模块：Phase 0 公共基础（支撑 M01 账号与鉴权、M08 反馈审计等模块，对应 docs/specs/00 第 4.1 节）。
核心职责：
- 映射 MySQL `sys_user` 表（B 端员工认证、RBAC 角色与启停状态）。
- 映射 MySQL `sys_audit_log` 表（关键管理操作、权限变更与反馈审计溯源留痕）。
核心对外导出：
- `SysUser`、`SysAuditLog`
"""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Enum, Index, JSON, SmallInteger, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SysUser(Base):
    """B 端员工账号表 ORM 模型（`sys_user`）。

    用于 B 端登录认证与基于角色的权限控制（`admin` / `editor` / `staff`）；
    `status=0` 表示禁用账号，鉴权依赖需据此即时拒绝访问。
    """

    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(
        Enum("admin", "editor", "staff", name="sys_user_role"),
        nullable=False,
        default="staff",
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, comment="1启用 0禁用")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class SysAuditLog(Base):
    """系统操作审计日志表 ORM 模型（`sys_audit_log`）。

    记录 B 端敏感操作（如文档权限变更、反馈审计快照查看、用户启停）及对应 `trace_id`，
    满足红线 1 中 B 端反馈审计留痕要求。
    """

    __tablename__ = "sys_audit_log"
    # 按操作类型与时间联合索引，便于后台按事件类别分页检索审计记录
    __table_args__ = (Index("idx_action_time", "action", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
