"""M01 B 端管理员员工路由，导出列表、新增、编辑、启停及重置密码接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.deps import DbSessionDep, require_roles
from app.core.response import ApiResponse, PageData, ok
from app.schemas.user import (
    UserCreateRequest,
    UserItemResponse,
    UserListQuery,
    UserResetPasswordRequest,
    UserStatusRequest,
    UserStatusResponse,
    UserUpdateRequest,
)
from app.services.user_service import UserService

router = APIRouter(prefix="/b/users", tags=["B-Users"])
_admin = Depends(require_roles("admin"))


@router.get("", response_model=ApiResponse[PageData[UserItemResponse]])
async def list_users(query: Annotated[UserListQuery, Query()], db=DbSessionDep, ctx=_admin):
    """分页查看可按角色、状态及名称筛选的员工列表。"""
    return ok(await UserService.list_users(db, query))


@router.post("", response_model=ApiResponse[UserItemResponse])
async def create_user(body: UserCreateRequest, db=DbSessionDep, ctx=_admin):
    """新增指定角色的员工。"""
    return ok(await UserService.create_user(db, body, ctx))


@router.put("/{id}", response_model=ApiResponse[UserItemResponse])
async def update_user(id: int, body: UserUpdateRequest, db=DbSessionDep, ctx=_admin):
    """编辑员工昵称与角色。"""
    return ok(await UserService.update_user(db, id, body, ctx))


@router.patch("/{id}/status", response_model=ApiResponse[UserStatusResponse])
async def update_status(id: int, body: UserStatusRequest, db=DbSessionDep, ctx=_admin):
    """变更指定员工启停状态。"""
    return ok(await UserService.update_status(db, id, body, ctx))


@router.post("/{id}/reset-password", response_model=ApiResponse[None])
async def reset_password(id: int, body: UserResetPasswordRequest, db=DbSessionDep, ctx=_admin):
    """重置指定员工密码。"""
    await UserService.reset_password(db, id, body, ctx)
    return ok()
