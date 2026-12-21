"""M07 图片代理离线验收，覆盖访问权限、版本时效及缓存。"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from app.services.image_proxy_service import ImageProxyService

IMAGE_KEY = "img_phase1_key"


def _image_row(db, *, visibility="public", status=1, version=2, deleted=False, valid_to=None):
    """配置联查结果以覆盖在线状态、预览签名与图片可见性。"""
    image = SimpleNamespace(
        image_key=IMAGE_KEY,
        version=version,
        visibility=visibility,
        mime_type="image/png",
        minio_object_key="1/v2/image.png",
    )
    doc = SimpleNamespace(
        is_enabled=status,
        parse_status="ready",
        current_version=2,
        visibility=visibility,
        valid_from=date(2020, 1, 1),
        valid_to=valid_to,
    )
    db.execute.return_value = Mock(one_or_none=Mock(return_value=None if deleted else (image, doc)))


def test_image_internal_denied_and_errors_no_store(phase1_api):
    """匿名访客无法读取内部图片，鉴权拒绝与缺失均禁止缓存。"""
    client, db, _ = phase1_api
    _image_row(db, visibility="internal")
    response = client.get(f"/api/v1/common/images/{IMAGE_KEY}")
    assert (response.status_code, response.json()["code"]) == (403, 40301)
    assert response.headers["Cache-Control"] == "no-store"
    response = client.get("/api/v1/common/images/not!")
    assert (response.status_code, response.json()["code"]) == (404, 40401)
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "conditions", [{"status": 0}, {"version": 1}, {"valid_to": date(2020, 2, 1)}]
)
def test_image_online_state_and_preview(phase1_api, monkeypatch, conditions):
    """在线签名不能访问禁用、过期与旧版本图片，管理签名仍可预览。"""
    client, db, _ = phase1_api
    _image_row(db, **conditions)
    upstream = Mock(headers={"Content-Length": "3"})
    upstream.read.side_effect = [b"img", b""]
    monkeypatch.setattr(ImageProxyService, "open_minio_object", AsyncMock(return_value=upstream))
    online, _ = ImageProxyService.generate_image_token(IMAGE_KEY)
    preview, _ = ImageProxyService.generate_image_token(IMAGE_KEY, purpose="admin_preview")
    disallowed = client.get(f"/api/v1/common/images/{IMAGE_KEY}", params={"token": online})
    assert disallowed.status_code == 404
    assert disallowed.headers["Cache-Control"] == "no-store"
    allowed = client.get(f"/api/v1/common/images/{IMAGE_KEY}", params={"token": preview})
    assert allowed.content == b"img"
    assert allowed.headers["Cache-Control"] == "private, no-store"
    upstream.close.assert_called_once()
    upstream.release_conn.assert_called_once()


def test_public_image_is_streamed_with_cache_header(phase1_api, monkeypatch):
    """匿名读取在线公开图时返回二进制及缓存上限，关闭上游对象。"""
    client, db, _ = phase1_api
    _image_row(db)
    upstream = Mock(headers={"Content-Length": "3"})
    upstream.read.side_effect = [b"img", b""]
    monkeypatch.setattr(ImageProxyService, "open_minio_object", AsyncMock(return_value=upstream))
    response = client.get(f"/api/v1/common/images/{IMAGE_KEY}")
    assert (response.status_code, response.content) == (200, b"img")
    assert response.headers["Cache-Control"] == "public, max-age=60"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    upstream.release_conn.assert_called_once()
