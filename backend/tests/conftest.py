"""Phase 0 / Phase 1 测试入口，隔离开发配置并导出模拟存储客户端 phase1_api。"""

import os
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

# 应用导入时就会创建 Celery 配置，必须提前选用测试环境，避免离线测试依赖云端凭证。
os.environ["APP_ENV"] = "test"

from app.api.v1 import common_images
from app.core import deps
from app.core.config import Settings
from app.main import create_app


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
