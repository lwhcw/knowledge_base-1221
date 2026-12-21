"""M01 审计服务，导出 AuditService 供业务事务登记操作记录。"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import SysAuditLog

_REDACT = {
    "password",
    "old_password",
    "new_password",
    "password_hash",
    "access_token",
    "token",
    "secret",
}


def _redact(value):
    """递归清除审计详情中的敏感值，包括嵌套列表。"""
    if isinstance(value, dict):
        return {
            key: "***" if key.lower() in _REDACT else _redact(item) for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_redact(item) for item in value]
    return value


class AuditService:
    """登记审计记录，提交权保留给业务事务。"""

    @staticmethod
    async def record(
        db: AsyncSession,
        *,
        user_id,
        action,
        target_type,
        target_id,
        detail=None,
        ip=None,
        trace_id=None,
    ) -> None:
        """将脱敏审计日志加入指定数据库会话，随业务提交或回滚。"""
        db.add(
            SysAuditLog(
                user_id=user_id,
                action=action,
                target_type=target_type,
                target_id=str(target_id),
                detail=_redact(detail),
                ip=ip,
                trace_id=trace_id,
            )
        )
