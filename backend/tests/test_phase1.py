"""Phase 1 离线回归，覆盖 M01 鉴权与 M02/M07/M09 关键边界。"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from app.api.v1 import common_images
from app.core import deps
from app.core.config import Settings
from app.core.security import create_access_token, hash_password
from app.main import create_app
from app.providers.base import ChatMessage, RerankResult, WebSearchUnavailableError
from app.providers.embedding import OpenAICompatEmbeddingModel
from app.providers.llm import OpenAICompatChatModel
from app.providers.mcp_search import FallbackWebSearchTool, _arguments, _normalize
from app.providers.rerank import SafeRerankWrapper
from app.services.dict_service import DictService
from app.services.image_proxy_service import ImageProxyService
from fastapi.testclient import TestClient

IMAGE_KEY = "img_phase1_key"


@pytest.fixture
def api(monkeypatch):
    """为正常 HTTP 路由替换外部数据库和 Redis，应用仍使用原始依赖链。"""
    monkeypatch.setattr("app.main.get_settings", lambda: Settings(APP_ENV="test"))
    app = create_app()
    db = AsyncMock()
    db.add = Mock()
    redis = AsyncMock()
    redis.exists.return_value = 0

    async def database():
        yield db

    app.dependency_overrides[deps.get_db] = database
    monkeypatch.setattr(deps, "get_redis", lambda: redis)
    monkeypatch.setattr(common_images, "get_redis", lambda: redis)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, db, redis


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


def test_image_internal_denied_and_errors_no_store(api):
    """匿名访客无法读取内部图片，鉴权拒绝与缺失均禁止缓存。"""
    client, db, _ = api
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
def test_image_online_state_and_preview(api, monkeypatch, conditions):
    """在线签名不能访问禁用、过期与旧版本图片，管理签名仍可预览。"""
    client, db, _ = api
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


def test_public_tree_pruning_and_visitor_header(api):
    """C 端回传访客凭证并剪掉禁用父级下的全部后代。"""
    client, db, _ = api
    db.scalars.return_value = [
        SimpleNamespace(
            id=1,
            parent_id=None,
            name="云南",
            level="province",
            path="/云南",
            aliases=None,
            sort_order=0,
            is_enabled=1,
        ),
        SimpleNamespace(
            id=3,
            parent_id=2,
            name="大理古城",
            level="scenic",
            path="/云南/大理/大理古城",
            aliases=["大理老城"],
            sort_order=0,
            is_enabled=1,
        ),
    ]
    response = client.get("/api/v1/c/dict/destinations/tree")
    assert response.headers["X-Session-Id"].startswith("vis_")
    assert response.json()["data"] == [
        {
            "id": 1,
            "parent_id": None,
            "name": "云南",
            "level": "province",
            "path": "/云南",
            "sort_order": 0,
            "children": [],
        }
    ]
    bad = client.get("/api/v1/c/dict/destinations/tree", headers={"X-Session-Id": "bad!"})
    assert (bad.status_code, bad.json()["code"]) == (400, 40001)


def test_b_role_live_and_blacklist(api):
    """员工角色以实时数据库为准，且黑名单优先于存储读取。"""
    client, db, redis = api
    token, _, _ = create_access_token(1, "employee", "admin")
    db.get.return_value = SimpleNamespace(id=1, username="employee", role="staff", status=1)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.get("/api/v1/b/users", headers=headers)
    assert (response.status_code, response.json()["code"]) == (403, 40302)
    redis.exists.return_value = 1
    response = client.get("/api/v1/b/auth/me", headers=headers)
    assert (response.status_code, response.json()["code"]) == (401, 40101)


def test_login_validation_does_not_echo_password(api):
    """认证请求校验错误不会回显原始密码或整个请求对象。"""
    client, _, _ = api
    response = client.post("/api/v1/b/auth/login", json={"username": "admin", "password": "abcde"})
    assert response.status_code == 400
    assert "abcde" not in response.text


def test_login_and_logout(api, monkeypatch):
    """正常登录记录审计和时间，登出撤销正在使用的 JWT。"""
    client, db, redis = api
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
    monkeypatch.setattr("app.services.auth_service.get_redis", lambda: redis)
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


async def test_destination_keyword_retains_parent():
    """目的地树按别名命中后保留其祖先。"""
    db = AsyncMock()
    db.scalars.return_value = [
        SimpleNamespace(
            id=1,
            parent_id=None,
            name="云南",
            level="province",
            path="/云南",
            aliases=[],
            sort_order=0,
            is_enabled=1,
        ),
        SimpleNamespace(
            id=2,
            parent_id=1,
            name="大理",
            level="city",
            path="/云南/大理",
            aliases=["大理州"],
            sort_order=0,
            is_enabled=1,
        ),
    ]
    tree = await DictService.get_destination_tree(db, include_disabled=True, keyword="大理州")
    assert tree[0].children[0].id == 2


async def test_embedding_protocol_and_rerank_indices():
    """验证标准稠密向量返回、分批保护与原始下标回映射。"""

    def send(request):
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 1024}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = OpenAICompatEmbeddingModel(client, Settings(EMBED_BASE_URL="http://localhost/v1"))
        assert len(await model.aembed_query("大理")) == 1024

    reranker = AsyncMock()
    reranker.arerank.side_effect = lambda q, docs, top_n: [RerankResult(len(docs) - 1, 0.9)]
    wrapper = SafeRerankWrapper(reranker)
    results = await wrapper.arerank("query", ["", "文" * 8000, *(["候选"] * 619)], top_n=5)
    assert [result.index for result in results] == [500, 620]
    batches = [call.args[1] for call in reranker.arerank.await_args_list]
    assert list(map(len, batches)) == [500, 120]
    assert len(batches[0][0]) == 2400


async def test_bocha_mapping_and_fallback():
    """博查响应归一化，并在主 MCP 不可用时调用备用工具。"""
    assert _arguments("bocha", "大理", 2, "week") == {
        "query": "大理",
        "count": 2,
        "freshness": "oneWeek",
    }
    response = SimpleNamespace(
        isError=False,
        structuredContent={
            "data": {
                "webPages": {
                    "value": [
                        {
                            "name": "来源",
                            "url": "https://example.org/a",
                            "summary": "摘要",
                            "datePublished": "2026-12-21",
                        }
                    ]
                }
            }
        },
    )
    items = _normalize(response, 2)
    assert (items[0].title, items[0].domain, items[0].published_at) == (
        "来源",
        "example.org",
        "2026-12-21",
    )
    primary, fallback = AsyncMock(), AsyncMock()
    primary.asearch.side_effect = WebSearchUnavailableError()
    fallback.asearch.return_value = items
    assert await FallbackWebSearchTool(primary, fallback).asearch("大理") == items


async def test_chat_retries_invalid_json_and_closes_stream():
    """结构化输出容错后返回字典，流式迭代退出时释放上游。"""
    completion = AsyncMock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=completion)))
    model = OpenAICompatChatModel(client, "phase1-chat", 3)
    completion.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="无效 JSON"))]),
        SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content='```json\n{"ok": true}\n```'))
            ],
            usage=None,
        ),
    ]
    messages = [ChatMessage("user", "输出 JSON")]
    assert await model.ainvoke_json(messages) == {"ok": True}
    assert len(completion.await_args.kwargs["messages"]) == 2
    stream = AsyncMock()
    stream.__aenter__.return_value = stream
    stream.__aiter__.return_value = [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="大理"))])
    ]
    completion.side_effect = None
    completion.return_value = stream
    assert [delta async for delta in model.astream(messages)] == ["大理"]
    stream.__aexit__.assert_awaited_once()
