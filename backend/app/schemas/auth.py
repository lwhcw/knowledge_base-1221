"""M01 登录、个人资料、改密与服务端请求上下文 DTO。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    model_validator,
)

Role = Literal["admin", "editor", "staff"]
Status = Literal[0, 1]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=64)]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class RequestContext(BaseModel):
    """服务端派生的不可变请求身份、权限和审计上下文。"""

    model_config = ConfigDict(frozen=True)
    client_type: Literal["b_end", "c_end"]
    access_scope: tuple[Literal["public", "internal"], ...]
    user_id: int | None = None
    username: str | None = None
    role: Role | None = None
    visitor_id: str | None = None
    jti: str | None = None
    ip: str = ""
    trace_id: str = "-"


def validate_password(value: str) -> str:
    """校验新密码复杂度和 bcrypt 输入上限，返回原始密码。"""
    if (
        not any(c.isalpha() for c in value)
        or not any(c.isdecimal() for c in value)
        or len(value.encode()) > 72
        or "\x00" in value
    ):
        raise ValueError("密码须含字母与数字，且不得超过 72 字节或包含空字符")
    return value


Password = Annotated[
    str, StringConstraints(min_length=8, max_length=64), AfterValidator(validate_password)
]
LoginPassword = Annotated[str, StringConstraints(min_length=6, max_length=64)]


class LoginRequest(BaseModel):
    """接收登录用户名与密码。"""

    username: Username
    password: LoginPassword


class UserInfoResponse(BaseModel):
    """返回当前用户基础资料，排除密码哈希。"""

    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    display_name: str
    role: Role
    status: Status
    last_login_at: datetime | None


class MeResponse(UserInfoResponse):
    """返回当前用户资料及服务端可见性范围。"""

    access_scope: tuple[str, ...]
    created_at: datetime


class LoginResponse(BaseModel):
    """返回 JWT、有效秒数与用户基础资料。"""

    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int
    user: UserInfoResponse


class ChangePasswordRequest(BaseModel):
    """接收旧密码和符合复杂度规则的新密码。"""

    old_password: LoginPassword
    new_password: Password

    @model_validator(mode="after")
    def check_difference(self):
        """拒绝与旧密码相同的新密码。"""
        if self.old_password == self.new_password:
            raise ValueError("新密码不能与旧密码相同")
        return self
