"""M01 账号与鉴权离线验收，覆盖登录、令牌撤销与实时角色。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.core.exceptions import BusinessError
from app.core.rate_limit import check_sliding_window_rate_limit
from app.core.security import create_access_token, hash_password


def test_b_role_live_and_blacklist(phase1_api):
    """员工角色以实时数据库为准，且黑名单优先于存储读取。"""
    client, db, redis = phase1_api
    token, _, _ = create_access_token(1, "employee", "admin")
    db.get.return_value = SimpleNamespace(id=1, username="employee", role="staff", status=1)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.get("/api/v1/b/users", headers=headers)
    assert (response.status_code, response.json()["code"]) == (403, 40302)
    redis.exists.return_value = 1
    response = client.get("/api/v1/b/auth/me", headers=headers)
    assert (response.status_code, response.json()["code"]) == (401, 40101)


def test_login_validation_does_not_echo_password(phase1_api):
    """认证请求校验错误不会回显原始密码或整个请求对象。"""
    client, _, _ = phase1_api
    response = client.post("/api/v1/b/auth/login", json={"username": "admin", "password": "abcde"})
    assert response.status_code == 400
    assert "abcde" not in response.text


def test_login_and_logout(phase1_api):
    """正常登录记录审计和时间，登出撤销正在使用的 JWT。"""
    client, db, redis = phase1_api
    user = SimpleNamespace(
        id=9,
        username="employee",
        display_name="员工",
        role="editor",
        status=1,
        password_hash=hash_password("Phase1Pass"),
        last_login_at=None,
    )
    db.scalar.return_value = user
    db.get.return_value = user
    denied = client.post(
        "/api/v1/b/auth/login", json={"username": "employee", "password": "wrong123"}
    )
    assert (denied.status_code, denied.json()["code"]) == (401, 40102)
    login = client.post(
        "/api/v1/b/auth/login", json={"username": "employee", "password": "Phase1Pass"}
    )
    assert login.status_code == 200
    assert user.last_login_at is not None
    data = login.json()["data"]
    assert "password_hash" not in data["user"]
    headers = {"Authorization": f"Bearer {data['access_token']}"}
    assert client.post("/api/v1/b/auth/logout", headers=headers).status_code == 200
    assert redis.set.await_args.args[0].startswith("tk:jwt:blacklist:")
    assert redis.set.await_args.kwargs["ex"] > 0
    assert [call.args[0].action for call in db.add.call_args_list] == [
        "auth_login_failed",
        "auth_login",
        "auth_logout",
    ]


async def test_rate_limit_rejects_exhausted_visitor_quota():
    """Redis 返回配额耗尽时抛出 42901，并使用访客维度的限流键。"""
    redis = AsyncMock()
    redis.eval.return_value = [0, 0]
    key = "tk:rl:c:qa:127.0.0.1:vis_test_visitor"
    with pytest.raises(BusinessError) as error:
        await check_sliding_window_rate_limit(redis, key, 20)
    assert (error.value.http_status, error.value.code) == (429, 42901)
    assert redis.eval.await_args.args[1:5] == (1, key, 20, 60)
