"""M01 员工管理请求、筛选和响应 DTO。"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.schemas.auth import DisplayName, Password, Role, Status, UserInfoResponse


class UserCreateRequest(BaseModel):
    """校验新增员工的账户、初始密码与角色。"""

    username: Annotated[
        str, StringConstraints(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    ]
    password: Password
    display_name: DisplayName
    role: Role
    status: Status = 1


class UserUpdateRequest(BaseModel):
    """仅接收员工昵称与角色。"""

    model_config = ConfigDict(extra="forbid")
    display_name: DisplayName
    role: Role


class UserStatusRequest(BaseModel):
    """接收目标员工启停状态。"""

    status: Status


class UserStatusResponse(UserStatusRequest):
    """返回员工 ID 和更新后的启停状态。"""

    id: int


class UserResetPasswordRequest(BaseModel):
    """接收管理员设置的新密码。"""

    new_password: Password


class UserListQuery(BaseModel):
    """描述员工分页与筛选条件。"""

    keyword: str | None = None
    role: Role | None = None
    status: Status | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class UserItemResponse(UserInfoResponse):
    """返回员工管理列表及写操作的公开字段。"""

    created_at: datetime
    updated_at: datetime
