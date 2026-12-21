import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

import jwt
from passlib.context import CryptContext

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

ClientType = Literal["c_end", "b_end"]
Visibility = Literal["public", "internal"]
ImageSignPurpose = Literal["online", "admin_preview"]


@dataclass(frozen=True)
class RequestContext:
    """不可变请求权限上下文，仅由服务端根据鉴权结果构造。"""

    client_type: ClientType
    access_scope: tuple[Visibility, ...]
    user_id: int | None = None
    username: str | None = None
    role: str | None = None
    visitor_id: str | None = None
    jti: str | None = None


def build_c_context(visitor_id: str) -> RequestContext:
    """C 端上下文（D2）：X-Session-Id 为匿名访客凭证 visitor_id，权限强制锁定 public。"""
    return RequestContext(
        client_type="c_end",
        access_scope=("public",),
        visitor_id=visitor_id,
    )


def build_b_context(user_id: int, username: str, role: str, jti: str) -> RequestContext:
    """B 端上下文：默认可访问 public + internal。"""
    return RequestContext(
        client_type="b_end",
        access_scope=("public", "internal"),
        user_id=user_id,
        username=username,
        role=role,
        jti=jti,
    )


def resolve_effective_scope(
    ctx: RequestContext,
    visibility_filter: str | None = None,
) -> list[Visibility]:
    """
    红线 1 强制收窄逻辑：
    - 实际可见范围 = ctx.access_scope ∩ requested_filter
    - C 端无论传入什么 visibility_filter，结果始终只能是 ["public"]；若显式传 "internal" 直接 40301。
    - B 端传 "public" 可模拟 C 端视角；传 "internal" 仅查内部；传 None/"all" 查全部。
    """
    allowed = set(ctx.access_scope)
    if visibility_filter is None or visibility_filter == "all":
        return sorted(allowed)  # type: ignore[return-value]
    if visibility_filter not in ("public", "internal"):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, f"非法的 visibility_filter: {visibility_filter}")
    if visibility_filter not in allowed:
        raise BusinessError(ErrorCode.FORBIDDEN, "无权扩大可见性检索范围")
    return [visibility_filter]  # type: ignore[list-item]


def hash_password(plain_password: str) -> str:
    return pwd_context.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    return pwd_context.verify(plain_password, password_hash)


def create_access_token(user_id: int, username: str, role: str) -> tuple[str, str, int]:
    """签发 B 端 JWT，返回 (token, jti, expires_in_seconds)。"""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    expires_delta = timedelta(minutes=settings.JWT_EXPIRE_MINUTES)
    exp = now + expires_delta
    jti = uuid.uuid4().hex
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "jti": jti,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return token, jti, int(expires_delta.total_seconds())


def decode_access_token(token: str) -> dict:
    settings = get_settings()
    try:
        return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise BusinessError(ErrorCode.UNAUTHORIZED, "登录凭证无效或已过期") from exc


def sign_image_token(
    image_key: str,
    purpose: ImageSignPurpose = "online",
    ttl_seconds: int | None = None,
) -> tuple[str, int]:
    """M07 域分离 HMAC-SHA256 短时图片签名（D4 绑定 purpose），返回 (token, exp_ts)。"""
    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.IMAGE_SIGN_TTL_SECONDS
    exp_ts = int(time.time()) + ttl
    msg = f"img:{purpose}:{image_key}:{exp_ts}".encode("utf-8")
    sig = hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{purpose}.{exp_ts}.{sig}", exp_ts


def verify_image_token(
    image_key: str,
    token: str,
    expected_purpose: ImageSignPurpose | None = None,
) -> tuple[bool, ImageSignPurpose | None]:
    """恒定时间校验短时图片签名并检查是否过期，返回 (is_valid, purpose)。"""
    settings = get_settings()
    parts = token.split(".", 2)
    if len(parts) != 3:
        return False, None
    purpose_str, exp_str, sig = parts
    if purpose_str not in ("online", "admin_preview"):
        return False, None
    if expected_purpose is not None and purpose_str != expected_purpose:
        return False, None
    try:
        exp_ts = int(exp_str)
    except ValueError:
        return False, None
    if exp_ts < int(time.time()):
        return False, None
    msg = f"img:{purpose_str}:{image_key}:{exp_ts}".encode("utf-8")
    expected = hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, None
    return True, purpose_str  # type: ignore[return-value]


def compute_public_image_cache_control(remaining_valid_seconds: int | None) -> str:
    """D4 公开图片缓存头：不超过 60 秒且不超过文档剩余有效秒数。"""
    max_age = 60 if remaining_valid_seconds is None else max(0, min(60, int(remaining_valid_seconds)))
    if max_age == 0:
        return "no-store"
    return f"public, max-age={max_age}"
