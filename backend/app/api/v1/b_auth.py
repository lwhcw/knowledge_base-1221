"""M01 B 端认证路由，导出登录、登出、个人资料和改密接口。"""

from fastapi import APIRouter, Depends, Request

from app.core.deps import DbSessionDep, get_b_context
from app.core.rate_limit import get_client_ip
from app.core.response import ApiResponse, ok
from app.core.trace import get_trace_id
from app.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    MeResponse,
)
from app.services.auth_service import AuthService

router = APIRouter(prefix="/b/auth", tags=["B-Auth"])
_authenticated = Depends(get_b_context)


@router.post("/login", response_model=ApiResponse[LoginResponse])
async def login(body: LoginRequest, request: Request, db=DbSessionDep):
    """校验账号密码并签发访问凭证。"""
    return ok(await AuthService.login(db, body, ip=get_client_ip(request), trace_id=get_trace_id()))


@router.post("/logout", response_model=ApiResponse[None])
async def logout(request: Request, db=DbSessionDep, ctx=_authenticated):
    """将当前登录凭证即时撤销。"""
    await AuthService.logout(db, ctx, request.state.jwt_claims)
    return ok()


@router.get("/me", response_model=ApiResponse[MeResponse])
async def get_me(db=DbSessionDep, ctx=_authenticated):
    """返回当前员工与权限范围。"""
    return ok(await AuthService.get_me(db, ctx))


@router.put("/password", response_model=ApiResponse[None])
async def change_password(
    body: ChangePasswordRequest, request: Request, db=DbSessionDep, ctx=_authenticated
):
    """验证旧密码并修改当前员工密码，撤销当前登录。"""
    await AuthService.change_password(db, ctx, request.state.jwt_claims, body)
    return ok()
