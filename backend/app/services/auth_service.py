"""M01 认证服务，导出 AuthService 管理登录、撤销会话、密码与种子账号。"""

import asyncio
import time
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.core.security import create_access_token, hash_password, verify_password
from app.db.redis import get_redis
from app.models.user import SysUser
from app.schemas.auth import LoginResponse, MeResponse, UserInfoResponse
from app.services.audit_service import AuditService

_DEFAULT_ADMIN_PASSWORD = "Admin@123456"
# 使用合法 bcrypt 成本的占位哈希，使不存在的账号也执行一次同等成本的校验。
_DUMMY_HASH = "$2b$12$LQv3c1yqBWEsn.C.JTePxes5KLS.HG2EI6jlHqi.FJf.nVYRsT7mO"


async def _audit(db, action, user_id, target_id, ip, trace_id, detail=None) -> None:
    """在调用方事务中记录账号操作。"""
    await AuditService.record(
        db,
        action=action,
        user_id=user_id,
        target_type="user",
        target_id=target_id,
        ip=ip,
        trace_id=trace_id,
        detail=detail,
    )


async def _revoke(claims: dict) -> None:
    """将当前令牌撤销至其自然过期时间，失败时由调用方回滚业务写入。"""
    await get_redis().set(
        f"tk:jwt:blacklist:{claims['jti']}", "1", ex=max(1, int(claims["exp"] - time.time() + 1))
    )


class AuthService:
    """管理 B 端身份认证与账号初始化。"""

    @staticmethod
    async def login(db, body, *, ip: str, trace_id: str) -> LoginResponse:
        """校验密码和账号状态，写入审计后返回 JWT 与用户信息。"""
        user = await db.scalar(select(SysUser).where(SysUser.username == body.username))
        matched = await asyncio.to_thread(
            verify_password, body.password, user.password_hash if user else _DUMMY_HASH
        )
        if user is None or not matched or user.status != 1:
            disabled = user is not None and matched and user.status != 1
            await _audit(
                db,
                "auth_login_failed",
                user.id if user else None,
                body.username,
                ip,
                trace_id,
                {"reason": "disabled" if disabled else "credentials"},
            )
            await db.commit()
            if disabled:
                raise BusinessError(ErrorCode.USER_DISABLED, "账号已被禁用")
            raise BusinessError(ErrorCode.INVALID_CREDENTIALS, "用户名或密码错误")

        user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
        token, _, ttl = create_access_token(user.id, user.username, user.role)
        await _audit(db, "auth_login", user.id, user.id, ip, trace_id)
        await db.commit()
        return LoginResponse(
            access_token=token, expires_in=ttl, user=UserInfoResponse.model_validate(user)
        )

    @staticmethod
    async def logout(db, ctx, claims: dict) -> None:
        """撤销当前 JWT 并提交登出审计。"""
        await _revoke(claims)
        await _audit(db, "auth_logout", ctx.user_id, ctx.user_id, ctx.ip, ctx.trace_id)
        await db.commit()

    @staticmethod
    async def get_me(db, ctx) -> MeResponse:
        """返回经过鉴权的当前账号资料和服务端权限范围。"""
        user = await db.get(SysUser, ctx.user_id)
        return MeResponse(
            **UserInfoResponse.model_validate(user).model_dump(),
            created_at=user.created_at,
            access_scope=ctx.access_scope,
        )

    @staticmethod
    async def change_password(db, ctx, claims: dict, body) -> None:
        """锁定账号验证旧密码，撤销当前 JWT 并提交新密码和审计。"""
        user = await db.get(SysUser, ctx.user_id, with_for_update=True, populate_existing=True)
        if user is None or user.status != 1:
            raise BusinessError(ErrorCode.UNAUTHORIZED, "登录凭证无效")
        if not await asyncio.to_thread(verify_password, body.old_password, user.password_hash):
            raise BusinessError(ErrorCode.INVALID_CREDENTIALS, "旧密码错误")
        user.password_hash = await asyncio.to_thread(hash_password, body.new_password)
        # 先撤销令牌，Redis 失败时数据库事务会回滚；提交失败时调用方仍可用旧密码重新登录。
        await _revoke(claims)
        await _audit(db, "auth_change_password", user.id, user.id, ctx.ip, ctx.trace_id)
        await db.commit()

    @staticmethod
    async def ensure_seed_admin(db) -> None:
        """仅在缺少管理员时创建种子账号，允许同配置的多个实例并发启动。"""
        if await db.scalar(select(SysUser.id).where(SysUser.role == "admin").limit(1)) is not None:
            return
        settings = get_settings()
        password = settings.INIT_ADMIN_PASSWORD or _DEFAULT_ADMIN_PASSWORD
        if settings.APP_ENV == "prod" and password in {_DEFAULT_ADMIN_PASSWORD, "ChangeMe123!"}:
            logger.warning("生产初始管理员使用默认密码，请立即修改")
        db.add(
            SysUser(
                username=settings.INIT_ADMIN_USERNAME,
                display_name=settings.INIT_ADMIN_DISPLAY_NAME,
                password_hash=await asyncio.to_thread(hash_password, password),
                role="admin",
                status=1,
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            if await db.scalar(select(SysUser.id).where(SysUser.role == "admin").limit(1)) is None:
                raise
