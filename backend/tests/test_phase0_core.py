"""Phase 0 核心契约、双端权限红线与健康探活单元测试套件。

所属模块：Phase 0 公共基础（自动化验收测试层）
核心职责：
    在无外部五库容器依赖的离线环境下，验证红线 1 双端可见性作用域隔离、D4 图片 HMAC
    签名与缓存头策略、V1.1 配置默认值、红线 2 Milvus 描述契约锁，以及 `/health` 并行探活
    在全通与降级场景下的状态码与统一响应结构。
核心对外导出：
    - test_c_end_cannot_expand_visibility_scope: 验证 C 端越权请求 `internal` 被拦截
    - test_b_end_can_narrow_visibility_scope: 验证 B 端默认双权限及视角收窄
    - test_jwt_and_image_hmac_signature: 验证 JWT 与图片短时签名用途绑定及缓存上限
    - test_v11_settings_defaults: 验证 V1.1 精排降级门槛与入库分块默认配置
    - test_milvus_collection_description_contract: 验证 Milvus 2.5 中文 BM25 描述锁
    - test_health_endpoint_ok_and_degraded: 验证 `/health` 200 健康与 503 降级行为
"""

import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

# 必须在导入 app.main 之前注入 APP_ENV=test，避免 lifespan 尝试连接真实五库容器
os.environ["APP_ENV"] = "test"

from app.core.config import Settings  # noqa: E402
from app.core.exceptions import BusinessError, ErrorCode  # noqa: E402
from app.core.security import (  # noqa: E402
    build_b_context,
    build_c_context,
    compute_public_image_cache_control,
    create_access_token,
    decode_access_token,
    resolve_effective_scope,
    sign_image_token,
    verify_image_token,
)
from app.db.milvus import verify_collection_description  # noqa: E402
from app.main import create_app  # noqa: E402


def test_c_end_cannot_expand_visibility_scope():
    """验证红线 1 & D2：C 端绑定 `visitor_id` 且永远不可扩大至 `internal`。

    断言重点:
        C 端传入 `None` / `"all"` / `"public"` 均收敛为 `["public"]`；
        一旦显式传入 `"internal"`，必须抛出 `BusinessError(ErrorCode.FORBIDDEN)`。
    """
    ctx = build_c_context("vis_test_1")
    assert ctx.visitor_id == "vis_test_1"
    assert resolve_effective_scope(ctx, None) == ["public"]
    assert resolve_effective_scope(ctx, "all") == ["public"]
    assert resolve_effective_scope(ctx, "public") == ["public"]
    with pytest.raises(BusinessError) as exc_info:
        resolve_effective_scope(ctx, "internal")
    assert exc_info.value.code == ErrorCode.FORBIDDEN


def test_b_end_can_narrow_visibility_scope():
    """验证 B 端默认拥有 `public` + `internal` 权限，且支持按筛选条件收窄视角。"""
    ctx = build_b_context(user_id=1, username="admin", role="admin", jti="jti_1")
    assert resolve_effective_scope(ctx, None) == ["internal", "public"]
    assert resolve_effective_scope(ctx, "public") == ["public"]
    assert resolve_effective_scope(ctx, "internal") == ["internal"]


def test_jwt_and_image_hmac_signature():
    """验证 JWT 签发解包、D4 图片签名 `purpose` 绑定、过期拒绝与公开图片 60s 缓存上限。"""
    token, jti, expires_in = create_access_token(user_id=42, username="keeper", role="editor")
    payload = decode_access_token(token)
    assert payload["sub"] == "42"
    assert payload["jti"] == jti
    assert expires_in > 0

    online_token, _ = sign_image_token("img_20261221_abcd1234", purpose="online", ttl_seconds=60)
    assert verify_image_token("img_20261221_abcd1234", online_token, expected_purpose="online") == (True, "online")
    # 在线签名不可冒充 B 端管理预览签名，防止低权限 token 越权预览禁用/历史图
    assert verify_image_token("img_20261221_abcd1234", online_token, expected_purpose="admin_preview") == (False, None)
    assert verify_image_token("img_other", online_token) == (False, None)

    preview_token, _ = sign_image_token("img_20261221_abcd1234", purpose="admin_preview", ttl_seconds=60)
    assert verify_image_token("img_20261221_abcd1234", preview_token, expected_purpose="admin_preview") == (
        True,
        "admin_preview",
    )

    expired_token, _ = sign_image_token("img_20261221_abcd1234", purpose="online", ttl_seconds=-10)
    assert verify_image_token("img_20261221_abcd1234", expired_token) == (False, None)

    # 公开图片缓存遵循 max-age=min(60, 剩余有效秒数)，已过期时强制 no-store
    assert compute_public_image_cache_control(None) == "public, max-age=60"
    assert compute_public_image_cache_control(3600) == "public, max-age=60"
    assert compute_public_image_cache_control(25) == "public, max-age=25"
    assert compute_public_image_cache_control(0) == "no-store"


def test_v11_settings_defaults():
    """验证 V1.1 规范新增配置项（D5 精排降级门槛与 M04 分块默认参数）。"""
    s = Settings(APP_ENV="test")
    assert s.RERANK_FALLBACK_DENSE_THRESHOLD == 0.60
    assert s.INGEST_CHUNK_SIZE == 700
    assert s.INGEST_CHUNK_OVERLAP == 100
    assert s.INGEST_MAX_TABLE_CHARS == 3000


def test_milvus_collection_description_contract():
    """验证红线 2：Milvus 元数据描述锁必须包含模型、版本、维度与中文 BM25 标识。"""
    s = Settings(APP_ENV="test")
    assert s.expected_milvus_description == "embed_model=BAAI/bge-m3;version=v1.0;dim=1024;sparse=milvus_bm25_zh"
    verify_collection_description(s.expected_milvus_description, s.expected_milvus_description)
    with pytest.raises(RuntimeError):
        verify_collection_description("embed_model=other;version=v1.0;dim=768", s.expected_milvus_description)


def test_health_endpoint_ok_and_degraded():
    """验证 `/health` 并行探活 6 个存储依赖的全通（200）与单点降级（503）响应契约。"""
    app = create_app()
    # 通过 Mock 替换六路探活函数，隔离外部容器状态以确定性验证路由汇总与 X-Trace-Id 透传逻辑
    with (
        patch("app.main.ping_mysql", new=AsyncMock(return_value=True)),
        patch("app.main.ping_redis", new=AsyncMock(return_value=True)),
        patch("app.main.ping_milvus", new=AsyncMock(return_value=True)),
        patch("app.main.ping_neo4j", new=AsyncMock(return_value=True)),
        patch("app.main.ping_mongo", new=AsyncMock(return_value=True)),
        patch("app.main.ping_minio", new=AsyncMock(return_value=True)),
    ):
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        assert "X-Trace-Id" in resp.headers
        body = resp.json()
        assert body["code"] == 0
        assert body["data"]["status"] == "healthy"
        assert len(body["data"]["stores"]) == 6

    with (
        patch("app.main.ping_mysql", new=AsyncMock(return_value=True)),
        patch("app.main.ping_redis", new=AsyncMock(side_effect=RuntimeError("conn refused"))),
        patch("app.main.ping_milvus", new=AsyncMock(return_value=True)),
        patch("app.main.ping_neo4j", new=AsyncMock(return_value=True)),
        patch("app.main.ping_mongo", new=AsyncMock(return_value=True)),
        patch("app.main.ping_minio", new=AsyncMock(return_value=True)),
    ):
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["code"] == 50001
        assert body["data"]["status"] == "degraded"
        assert body["data"]["stores"]["redis"]["status"] == "error"
