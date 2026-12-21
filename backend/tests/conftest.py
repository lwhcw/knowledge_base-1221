"""Phase 1 测试公共夹具，提供使用模拟存储的 HTTP 客户端。"""

from unittest.mock import AsyncMock, Mock

import pytest
from app.api.v1 import common_images
from app.core import deps
from app.core.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


@pytest.fixture
def phase1_api(monkeypatch):
    """为正常 HTTP 路由替换外部数据库和 Redis，应用仍使用原始依赖链。"""
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(APP_ENV="test"))
    app = create_app()
    db = AsyncMock()
    db.add = Mock()
    redis = AsyncMock()
    redis.exists.return_value = 0

    async def database():
        """为每个请求返回当前测试设置的会话。"""
        yield db

    app.dependency_overrides[deps.get_db] = database
    monkeypatch.setattr(deps, "get_redis", lambda: redis)
    monkeypatch.setattr(common_images, "get_redis", lambda: redis)
    monkeypatch.setattr("app.services.auth_service.get_redis", lambda: redis)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, db, redis
