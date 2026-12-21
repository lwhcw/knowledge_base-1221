"""Phase 0 核心契约与权限基础单元测试。"""

import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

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
    """红线 1 & D2：C 端绑定 visitor_id 且永远只能检索 public，传入 internal 必须抛出 40301。"""
    ctx = build_c_context("vis_test_1")
    assert ctx.visitor_id == "vis_test_1"
    assert resolve_effective_scope(ctx, None) == ["public"]
    assert resolve_effective_scope(ctx, "all") == ["public"]
    assert resolve_effective_scope(ctx, "public") == ["public"]
    with pytest.raises(BusinessError) as exc_info:
        resolve_effective_scope(ctx, "internal")
    assert exc_info.value.code == ErrorCode.FORBIDDEN


def test_b_end_can_narrow_visibility_scope():
    """B 端默认 public+internal，支持收窄模拟 C 端视角。"""
    ctx = build_b_context(user_id=1, username="admin", role="admin", jti="jti_1")
    assert resolve_effective_scope(ctx, None) == ["internal", "public"]
    assert resolve_effective_scope(ctx, "public") == ["public"]
    assert resolve_effective_scope(ctx, "internal") == ["internal"]


def test_jwt_and_image_hmac_signature():
    """JWT 签发解包、D4 图片签名 purpose 绑定与 60s 公开缓存上限。"""
    token, jti, expires_in = create_access_token(user_id=42, username="keeper", role="editor")
    payload = decode_access_token(token)
    assert payload["sub"] == "42"
    assert payload["jti"] == jti
    assert expires_in > 0

    online_token, _ = sign_image_token("img_20261221_abcd1234", purpose="online", ttl_seconds=60)
    assert verify_image_token("img_20261221_abcd1234", online_token, expected_purpose="online") == (True, "online")
    assert verify_image_token("img_20261221_abcd1234", online_token, expected_purpose="admin_preview") == (False, None)
    assert verify_image_token("img_other", online_token) == (False, None)

    preview_token, _ = sign_image_token("img_20261221_abcd1234", purpose="admin_preview", ttl_seconds=60)
    assert verify_image_token("img_20261221_abcd1234", preview_token, expected_purpose="admin_preview") == (
        True,
        "admin_preview",
    )

    expired_token, _ = sign_image_token("img_20261221_abcd1234", purpose="online", ttl_seconds=-10)
    assert verify_image_token("img_20261221_abcd1234", expired_token) == (False, None)

    assert compute_public_image_cache_control(None) == "public, max-age=60"
    assert compute_public_image_cache_control(3600) == "public, max-age=60"
    assert compute_public_image_cache_control(25) == "public, max-age=25"
    assert compute_public_image_cache_control(0) == "no-store"


def test_v11_settings_defaults():
    """校验 V1.1 新增配置项（D5 精排降级门槛与 M04 分块参数）。"""
    s = Settings(APP_ENV="test")
    assert s.RERANK_FALLBACK_DENSE_THRESHOLD == 0.60
    assert s.INGEST_CHUNK_SIZE == 700
    assert s.INGEST_CHUNK_OVERLAP == 100
    assert s.INGEST_MAX_TABLE_CHARS == 3000


def test_milvus_collection_description_contract():
    """红线 2：Milvus 元数据描述必须包含中文 BM25 与模型版本锁。"""
    s = Settings(APP_ENV="test")
    assert s.expected_milvus_description == "embed_model=BAAI/bge-m3;version=v1.0;dim=1024;sparse=milvus_bm25_zh"
    verify_collection_description(s.expected_milvus_description, s.expected_milvus_description)
    with pytest.raises(RuntimeError):
        verify_collection_description("embed_model=other;version=v1.0;dim=768", s.expected_milvus_description)


def test_health_endpoint_ok_and_degraded():
    """Phase 0 验收：/health 并行探活 6 个存储并返回统一响应体 + X-Trace-Id。"""
    app = create_app()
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
