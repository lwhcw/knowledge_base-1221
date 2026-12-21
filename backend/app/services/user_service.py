"""M01 员工管理服务，导出 UserService 及全量人员事务守卫。"""

import asyncio

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.core.security import hash_password
from app.models.user import SysUser
from app.schemas.user import UserItemResponse
from app.services.audit_service import AuditService


async def _get_user(db, user_id: int) -> SysUser:
    """锁定并读取最新用户记录，目标不存在时返回 40401。"""
    user = await db.get(SysUser, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        raise BusinessError(ErrorCode.NOT_FOUND, "用户不存在")
    return user


async def _active_admins(db) -> list[int]:
    """先于目标账号加锁，串行化可能让系统失去最后一个管理员的更新。"""
    return list(
        await db.scalars(
            select(SysUser.id)
            .where(SysUser.role == "admin", SysUser.status == 1)
            .order_by(SysUser.id)
            .with_for_update()
        )
    )


async def _audit(db, ctx, user, action: str, detail=None) -> None:
    """在写入用户数据的同一事务中记录变更信息。"""
    await AuditService.record(
        db,
        user_id=ctx.user_id,
        action=action,
        target_type="user",
        target_id=user.id,
        detail=detail,
        ip=ctx.ip,
        trace_id=ctx.trace_id,
    )


class UserService:
    """实现员工分页、账号创建、编辑、启停与密码重置。"""

    @staticmethod
    async def list_users(db, query) -> PageData[UserItemResponse]:
        """按关键字、角色和状态分页返回员工公开字段。"""
        filters = []
        if query.keyword:
            filters.append(
                or_(
                    SysUser.username.contains(query.keyword, autoescape=True),
                    SysUser.display_name.contains(query.keyword, autoescape=True),
                )
            )
        if query.role is not None:
            filters.append(SysUser.role == query.role)
        if query.status is not None:
            filters.append(SysUser.status == query.status)
        total = await db.scalar(select(func.count()).select_from(SysUser).where(*filters))
        users = await db.scalars(
            select(SysUser)
            .where(*filters)
            .order_by(SysUser.id)
            .offset((query.page - 1) * query.page_size)
            .limit(query.page_size)
        )
        return PageData[UserItemResponse](
            items=list(users), total=total, page=query.page, page_size=query.page_size
        )

    @staticmethod
    async def create_user(db, body, ctx) -> SysUser:
        """创建员工并登记审计，用户名冲突返回 40901。"""
        if await db.scalar(select(SysUser.id).where(SysUser.username == body.username)) is not None:
            raise BusinessError(ErrorCode.CONFLICT, "用户名已存在")
        user = SysUser(
            **body.model_dump(exclude={"password"}),
            password_hash=await asyncio.to_thread(hash_password, body.password),
        )
        db.add(user)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise BusinessError(ErrorCode.CONFLICT, "用户名已存在") from None
        # MySQL INSERT 不会随默认时间戳回包，先显式读回以便异步序列化。
        await db.refresh(user)
        await _audit(db, ctx, user, "user_create", {"role": user.role, "status": user.status})
        await db.commit()
        return user

    @staticmethod
    async def update_user(db, user_id: int, body, ctx) -> SysUser:
        """更新昵称与角色，确保至少保留一名启用的管理员。"""
        admins = await _active_admins(db)
        user = await _get_user(db, user_id)
        if admins == [user_id] and body.role != "admin":
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "不能降级最后一个启用的管理员")
        old_role = user.role
        user.display_name, user.role = body.display_name, body.role
        await _audit(db, ctx, user, "user_update", {"old_role": old_role, **body.model_dump()})
        await db.flush()
        await db.refresh(user)
        await db.commit()
        return user

    @staticmethod
    async def update_status(db, user_id: int, body, ctx) -> dict:
        """启用或禁用账号，拒绝禁用自己与最后一名启用管理员。"""
        admins = await _active_admins(db)
        user = await _get_user(db, user_id)
        if body.status == 0 and (user_id == ctx.user_id or admins == [user_id]):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "不能禁用自己或最后一个启用的管理员")
        previous = user.status
        user.status = body.status
        await _audit(
            db, ctx, user, "user_status_change", {"old_status": previous, "status": user.status}
        )
        await db.commit()
        return {"id": user.id, "status": user.status}

    @staticmethod
    async def reset_password(db, user_id: int, body, ctx) -> None:
        """更新目标账号的密码哈希并提交审计记录。"""
        user = await _get_user(db, user_id)
        user.password_hash = await asyncio.to_thread(hash_password, body.new_password)
        await _audit(db, ctx, user, "user_reset_password")
        await db.commit()
