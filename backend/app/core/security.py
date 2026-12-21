"""安全鉴权、权限上下文注入与短时图片签名模块。

所属模块：Phase 0 公共基础（对应 AGENTS.md 红线 1、D2 与 D4 规范）。
核心职责：
- 构造服务端不可变请求权限上下文 `RequestContext`，严格锁定 C 端仅可见 `public`、
  B 端可见 `public + internal`，并通过 `resolve_effective_scope()` 实施交集收窄。
- 提供 bcrypt 密码哈希校验与 B 端 JWT 签发/解析能力。
- 提供 M07 图片鉴权代理所需的域分离 HMAC-SHA256 短时签名及公开图片缓存头计算。
核心对外导出：
- 类型别名：`ClientType`、`Visibility`、`ImageSignPurpose`
- 数据类：`RequestContext`
- 函数：`build_c_context()`、`build_b_context()`、`resolve_effective_scope()`、
  `hash_password()`、`verify_password()`、`create_access_token()`、`decode_access_token()`、
  `sign_image_token()`、`verify_image_token()`、`compute_public_image_cache_control()`
"""

import base64
import hashlib
import hmac
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import bcrypt
import jwt

from app.core.config import get_settings
from app.core.exceptions import BusinessError, ErrorCode
from app.schemas.auth import RequestContext

BCRYPT_ROUNDS = 12

ClientType = Literal["c_end", "b_end"]
Visibility = Literal["public", "internal"]
ImageSignPurpose = Literal["online", "admin_preview"]


def build_c_context(visitor_id: str) -> RequestContext:
    """构造 C 端匿名访客权限上下文（D2）。

    Args:
        visitor_id: 来自请求头 `X-Session-Id`（或服务端新生成）的匿名访客凭证，
            用于会话归属校验与限流，独立于聊天 `session_id`。

    Returns:
        `access_scope` 强制锁定为 `("public",)` 的不可变 `RequestContext`。
    """
    return RequestContext(
        client_type="c_end",
        access_scope=("public",),
        visitor_id=visitor_id,
    )


def build_b_context(user_id: int, username: str, role: str, jti: str) -> RequestContext:
    """构造 B 端已登录员工权限上下文。

    Args:
        user_id: 员工主键 ID（`sys_user.id`）。
        username: 登录用户名。
        role: 角色标识（`admin` / `editor` / `staff`）。
        jti: 当前 JWT 唯一标识，用于登出黑名单校验。

    Returns:
        默认可访问 `("public", "internal")` 的不可变 `RequestContext`。
    """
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
    """计算本次查询/问答的最终生效可见性范围（红线 1 强制收窄）。

    核心原则：`effective_scope = ctx.access_scope ∩ requested_filter`，只允许收窄，
    绝不允许通过前端参数越权扩大。
    - C 端：传 `None`/`"all"`/`"public"` 时返回 `["public"]`；显式传 `"internal"` 直接抛 40301。
    - B 端：传 `None`/`"all"` 返回 `["internal", "public"]`；传 `"public"` 可模拟 C 端视角；
      传 `"internal"` 仅检索内部资料。

    Args:
        ctx: 服务端构造的当前请求权限上下文。
        visibility_filter: 前端可选传入的筛选值（`None` / `"all"` / `"public"` / `"internal"`）。

    Returns:
        按字典序稳定排序的可见性列表，便于直接参与缓存 Key 拼接与数据库过滤。

    Raises:
        BusinessError(ErrorCode.VALIDATION_ERROR): `visibility_filter` 不是合法枚举值。
        BusinessError(ErrorCode.FORBIDDEN): 试图请求超出 `ctx.access_scope` 的可见性范围。
    """
    allowed = set(ctx.access_scope)
    if visibility_filter is None or visibility_filter == "all":
        # 固定排序输出，确保 Redis 热点缓存 Key 中的 scope 片段具有确定性
        return sorted(allowed)  # type: ignore[return-value]
    if visibility_filter not in ("public", "internal"):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, f"非法的 visibility_filter: {visibility_filter}")
    # 红线 1：禁止任何端通过入参扩大自身 access_scope（特别是 C 端越权请求 internal）
    if visibility_filter not in allowed:
        raise BusinessError(ErrorCode.FORBIDDEN, "无权扩大可见性检索范围")
    return [visibility_filter]  # type: ignore[list-item]


def hash_password(plain_password: str) -> str:
    """使用原生 bcrypt 对明文密码生成带盐哈希（cost=12，禁止隐式截断）。

    Args:
        plain_password: 用户输入的明文密码（UTF-8 编码不超过 72 字节且不含 NUL）。

    Returns:
        可直接持久化至 `sys_user.password_hash` 的 UTF-8 哈希字符串。

    Raises:
        ValueError: 当明文包含 NUL 字节或 UTF-8 编码长度超过 bcrypt 72 字节上限时抛出。
    """
    raw = plain_password.encode("utf-8")
    # bcrypt 算法硬上限 72 字节；拒绝超长或含 NUL 密码，避免静默截断造成弱校验
    if len(raw) > 72 or "\x00" in plain_password:
        raise ValueError("密码包含非法字符或长度超过 72 字节上限")
    return bcrypt.hashpw(raw, bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    """校验明文密码与存储的 bcrypt 哈希是否匹配。

    Args:
        plain_password: 待校验的明文密码。
        password_hash: 数据库中存储的 bcrypt 哈希串。

    Returns:
        匹配返回 `True`，否则返回 `False`。
    """
    raw = plain_password.encode("utf-8")
    if len(raw) > 72 or "\x00" in plain_password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(raw, password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: int, username: str, role: str) -> tuple[str, str, int]:
    """签发 B 端访问令牌（JWT）。

    Args:
        user_id: 员工主键 ID。
        username: 员工登录用户名。
        role: 员工角色（`admin` / `editor` / `staff`）。

    Returns:
        三元组 `(token, jti, expires_in_seconds)`，其中 `jti` 用于登出时写入 Redis 黑名单。
    """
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
    """解析并验签 B 端 JWT。

    Args:
        token: 客户端传入的 Bearer Token 字符串。

    Returns:
        验签通过的 JWT payload 字典（含 `sub`、`username`、`role`、`jti`、`exp` 等）。

    Raises:
        BusinessError(ErrorCode.UNAUTHORIZED): Token 格式错误、签名无效或已过期。
    """
    settings = get_settings()
    try:
        claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM],
                            options={"require": ["sub", "iat", "exp", "jti"]})
        if not isinstance(claims["sub"], str) or not 0 < int(claims["sub"]) < 2**63:
            raise ValueError("非法账号 ID")
        if not isinstance(claims["jti"], str) or not claims["jti"]:
            raise ValueError("非法令牌 ID")
        return claims
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise BusinessError(ErrorCode.UNAUTHORIZED, "登录凭证无效或已过期") from exc


def _image_signature(secret: str, image_key: str, purpose: ImageSignPurpose, expiry: int) -> bytes:
    """按 M07 契约用域分离密钥生成 URL 安全的签名字节。"""
    key = hashlib.sha256(f"{secret}:image_sign_v1".encode()).digest()
    message = f"img:{purpose}:{image_key}:{expiry}".encode()
    return base64.urlsafe_b64encode(hmac.digest(key, message, "sha256")).rstrip(b"=")


def sign_image_token(
    image_key: str,
    purpose: ImageSignPurpose = "online",
    ttl_seconds: int | None = None,
) -> tuple[str, int]:
    """生成 M07 域分离 HMAC-SHA256 短时图片签名（D4）。

    签名载荷显式包含 `img:` 域前缀与 `purpose`（`online` / `admin_preview`），
    防止在线预览签名被跨用途复用为管理端历史图预览凭证。

    Args:
        image_key: 图片业务唯一键（`kb_document_image.image_key`）。
        purpose: 签名用途，默认为 `"online"`；管理端预览历史/禁用图须为 `"admin_preview"`。
        ttl_seconds: 可选的有效期秒数；默认读取 `Settings.IMAGE_SIGN_TTL_SECONDS`。

    Returns:
        二元组 `(token, exp_ts)`，签名部分采用无填充的 URL 安全 Base64。
    """
    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.IMAGE_SIGN_TTL_SECONDS
    exp_ts = int(time.time()) + ttl
    # 使用固定域前缀 "img:" 与 purpose 参与摘要，隔离其他 HMAC 场景及跨用途重放
    sig = _image_signature(settings.JWT_SECRET_KEY, image_key, purpose, exp_ts).decode("ascii")
    return f"{purpose}.{exp_ts}.{sig}", exp_ts


def verify_image_token(
    image_key: str,
    token: str,
    expected_purpose: ImageSignPurpose | None = None,
) -> tuple[bool, ImageSignPurpose | None]:
    """校验短时图片签名的完整性、用途与时效性（D4）。

    Args:
        image_key: 当前请求访问的图片唯一键。
        token: 请求参数中的签名串。
        expected_purpose: 可选的期望用途；若传入则强制要求签名内的 `purpose` 与之一致。

    Returns:
        二元组 `(is_valid, purpose)`；校验失败统一返回 `(False, None)`，不抛异常。
    """
    settings = get_settings()
    parts = token.split(".", 2)
    if len(parts) != 3 or len(token) > 100:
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
    if exp_str != str(exp_ts) or len(sig) != 43:
        return False, None
    expected = _image_signature(settings.JWT_SECRET_KEY, image_key, purpose_str, exp_ts)
    # 使用恒定时间比较，防止基于响应耗时的时序侧信道攻击推测 HMAC 签名
    if not hmac.compare_digest(sig.encode("utf-8"), expected):
        return False, None
    return True, purpose_str  # type: ignore[return-value]


def compute_public_image_cache_control(remaining_valid_seconds: int | None) -> str:
    """计算公开图片的 HTTP `Cache-Control` 响应头（D4）。

    公开图片缓存时间上限为 60 秒，且不得超过所属文档的剩余有效秒数，
    避免文档到期后仍被浏览器或 CDN 长时间缓存返回。

    Args:
        remaining_valid_seconds: 所属文档距离 `valid_to` 截止的剩余秒数；长期有效时为 `None`。

    Returns:
        `Cache-Control` 头字符串（如 `"public, max-age=60"` 或 `"no-store"`）。
    """
    max_age = 60 if remaining_valid_seconds is None else max(0, min(60, int(remaining_valid_seconds)))
    if max_age == 0:
        return "no-store"
    return f"public, max-age={max_age}"
