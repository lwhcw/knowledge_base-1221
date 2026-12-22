"""Phase 2 补齐功能回归测试：MinerU v4 四格式转换、ZIP 抽图归档、热同步、清理、Beat 与 M03 全量路由。

所属模块：M03 / M04 自动化测试守门
核心覆盖：
    - PDF / DOCX / TXT / MD 魔数校验、TXT 封装临时 DOCX、云端 MinerU v4 四步协议（含无头 PUT 校验）
    - MinerU 结果 ZIP 抽图去重、页眉重复小图标过滤与 `{{IMG:...}}` 占位符改写
    - 零重向量化元数据热同步（Milvus upsert 省略 sparse_vector + Neo4j 同步 category/destination_path）
    - 软删除级联清理、Celery Beat 过期巡检与僵死任务回收、M03 全部 15 个 REST 端点权限校验
"""

import zipfile
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import date, datetime
from io import BytesIO
from random import Random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from app.api.v1 import b_docs
from app.core.config import Settings, get_settings
from app.core.security import create_access_token
from app.ingestion import cleanup, converter, image_processor
from app.ingestion.chunker import IMAGE_PLACEHOLDER_RE
from app.ingestion.converter import (
    UPLOAD_FORMAT_ERROR_MSG,
    CorruptedFileError,
    DocumentConverter,
    EmptyContentError,
    UnsupportedFileFormatError,
    validate_raw_file,
    wrap_txt_to_docx,
)
from app.ingestion.image_processor import ImageProcessor
from app.models.document import KbDocument
from app.services import document_service, metadata_sync_service
from app.services.metadata_sync_service import MetadataSyncService
from app.tasks import beat_tasks, celery_app, ingest_tasks


def _make_png(seed: int, size: int = 48) -> bytes:
    """生成随机合法 PNG 图片字节（>1KB，确保不被当作极小装饰图标丢弃）。"""
    img = Image.frombytes("RGB", (size, size), Random(seed).randbytes(size * size * 3))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_mineru_zip(md_text: str, images: dict[str, bytes]) -> bytes:
    """构造模拟 MinerU v4 返回的结果 ZIP 压缩包。"""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("full.md", md_text.encode("utf-8"))
        for path, raw in images.items():
            zf.writestr(path, raw)
    return buf.getvalue()


def _auth(db, role: str) -> dict[str, str]:
    db.get.return_value = SimpleNamespace(id=5, username="tester", role=role, status=1)
    token, *_ = create_access_token(5, "tester", role)
    return {"Authorization": f"Bearer {token}"}


def test_validate_raw_file_four_formats_and_magic_bytes():
    """校验 4 种合法格式通过，伪装后缀、损坏 ZIP 与空正文均被拦截。"""
    valid_docx = wrap_txt_to_docx("大理古城\n\n人民路小吃街")
    validate_raw_file(b"%PDF-1.7\n%demo", "pdf")
    validate_raw_file(valid_docx, "docx")
    validate_raw_file("丽江古城攻略".encode("gb18030"), "txt")
    validate_raw_file(b"# Heading\nBody", "md")

    with pytest.raises(UnsupportedFileFormatError):
        validate_raw_file(b"data", "exe")
    with pytest.raises(CorruptedFileError):
        validate_raw_file(b"NOT_A_PDF", "pdf")
    with pytest.raises(CorruptedFileError):
        validate_raw_file(b"PK\x03\x04corrupted", "docx")
    with pytest.raises(EmptyContentError):
        validate_raw_file(b"   \n\t ", "txt")


@pytest.mark.asyncio
async def test_mineru_v4_cloud_flow_for_txt_and_zip_image_archiving(monkeypatch):
    """验证云端模式 TXT 封装临时 DOCX 提交 MinerU v4（无头 PUT）及 ZIP 抽图去重与页眉小图过滤。"""
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("MINERU_MODE", "cloud")
    monkeypatch.setenv("MINERU_API_TOKEN", "sk-test-token")
    get_settings.cache_clear()
    try:
        scenic_png = _make_png(11, 64)
        logo_png = _make_png(22, 48)
        md_content = (
            "# 苍山索道\n"
            "![苍山全景](images/scenic.png)\n"
            "![同图复用](images/scenic_copy.png)\n"
            + "![页眉](images/logo.png)\n" * 4
        )
        zip_bytes = _make_mineru_zip(
            md_content,
            {
                "images/scenic.png": scenic_png,
                "images/scenic_copy.png": scenic_png,
                "images/logo.png": logo_png,
            },
        )

        calls: list[tuple[str, str, dict | None]] = []

        class FakeResp:
            def __init__(self, json_data=None, content: bytes = b""):
                self._json = json_data
                self.content = content

            def raise_for_status(self) -> None:
                return None

            def json(self):
                return self._json

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, headers=None, json=None):
                calls.append(("POST", url, headers))
                assert json["files"][0]["name"].endswith(".docx")
                return FakeResp(
                    {"code": 0, "data": {"batch_id": "b_001", "file_urls": ["https://oss.test/put"]}}
                )

            def put(self, url, content=None, timeout=None, headers=None):
                # 关键断言：预签名 PUT 严禁附带 Authorization 或 Content-Type 头防 OSS 403
                assert headers is None
                assert content.startswith(b"PK\x03\x04")
                calls.append(("PUT", url, headers))
                return FakeResp()

            def get(self, url, headers=None, timeout=None):
                calls.append(("GET", url, headers))
                if "extract-results/batch/b_001" in url:
                    return FakeResp(
                        {
                            "code": 0,
                            "data": {
                                "extract_result": [
                                    {"state": "done", "full_zip_url": "https://oss.test/res.zip"}
                                ]
                            },
                        }
                    )
                return FakeResp(content=zip_bytes)

        monkeypatch.setattr(converter.httpx, "Client", FakeClient)
        result = DocumentConverter.convert_with_assets(
            "第一段\n\n第二段".encode(), "txt", "攻略.txt", visibility="public"
        )
        assert result.parser_used == "mineru_cloud_v4"
        assert "images/scenic.png" in result.zip_images
        assert [c[0] for c in calls] == ["POST", "PUT", "GET", "GET"]

        # 接着验证 ImageProcessor 抽图去重 + 过滤 >3 次重复小图标
        db = AsyncMock()
        db.add_all = MagicMock()
        sessions = MagicMock()
        sessions.begin.return_value.__aenter__.return_value = db
        upload = AsyncMock()
        monkeypatch.setattr(image_processor, "put_object_bytes", upload)
        rewritten, img_count = await ImageProcessor(sessions).process_markdown(
            result.markdown, 21, 1, "public", zip_images=result.zip_images
        )
        assert img_count == 1
        assert upload.await_count == 1
        keys = IMAGE_PLACEHOLDER_RE.findall(rewritten)
        assert len(keys) == 2 and keys[0] == keys[1]
        assert "images/logo.png" not in rewritten
        assert "页眉" not in rewritten
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("env", ["prod", "test"])
def test_mineru_non_dev_defaults_to_local(monkeypatch, env):
    """省略模式时，生产和测试环境即使有云端凭证也不自动外发文档。"""
    monkeypatch.delenv("MINERU_MODE", raising=False)
    settings = Settings(_env_file=None, APP_ENV=env, MINERU_API_TOKEN="test-token")
    assert settings.MINERU_MODE == "local"


def test_mineru_dev_default_requires_token(monkeypatch):
    """开发环境未指定模式时缺少凭证要明确报错，避免误连本地服务。"""
    monkeypatch.delenv("MINERU_MODE", raising=False)
    with pytest.raises(ValidationError, match="MINERU_API_TOKEN"):
        Settings(_env_file=None, APP_ENV="dev", MINERU_API_TOKEN="")


def test_mineru_settings_validation_and_deprecated_fields_removed(monkeypatch):
    """验证配置契约：已删除废弃项、local 无需云端 Token、prod 强制拒绝 cloud。"""
    assert "PDF_PARSER" not in Settings.model_fields
    assert "MINERU_ALLOW_INTERNAL" not in Settings.model_fields

    # 场景 11：local 模式缺少云端 Token 仍可正常工作
    local_cfg = Settings(
        _env_file=None,
        APP_ENV="dev",
        MINERU_MODE="local",
        MINERU_LOCAL_BASE_URL="http://mineru:8000",
        MINERU_API_TOKEN="",
    )
    assert local_cfg.MINERU_MODE == "local" and local_cfg.MINERU_API_TOKEN == ""

    # 场景 12：prod 环境拒绝 cloud 配置
    with pytest.raises(ValidationError, match="prod"):
        Settings(
            _env_file=None,
            APP_ENV="prod",
            MINERU_MODE="cloud",
            MINERU_API_TOKEN="sk-valid-token",
        )

    # cloud 模式缺少云端 Token 被 pydantic-settings 拒绝
    with pytest.raises(ValidationError, match="MINERU_API_TOKEN"):
        Settings(
            _env_file=None,
            APP_ENV="dev",
            MINERU_MODE="cloud",
            MINERU_API_TOKEN="",
        )


def test_cloud_mineru_public_and_internal_pdf_in_dev(monkeypatch):
    """开发环境省略模式时，公开与内部测试 PDF 均应通过云端 v4 完成解析。"""
    monkeypatch.delenv("MINERU_MODE", raising=False)
    settings = Settings(_env_file=None, APP_ENV="dev", MINERU_API_TOKEN="sk-cloud-secret")
    monkeypatch.setattr(converter, "get_settings", lambda: settings)
    get_settings.cache_clear()
    try:
        zip_bytes = _make_mineru_zip("# 公开攻略\n大理苍山", {})
        called_urls: list[str] = []

        class FakeResp:
            def __init__(self, json_data=None, content: bytes = b""):
                self._json = json_data
                self.content = content

            def raise_for_status(self) -> None:
                return None

            def json(self):
                return self._json

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, headers=None, json=None):
                called_urls.append(url)
                return FakeResp(
                    {"code": 0, "data": {"batch_id": "pdf_001", "file_urls": ["https://oss.test/p"]}}
                )

            def put(self, url, content=None, timeout=None, headers=None):
                called_urls.append(url)
                return FakeResp()

            def get(self, url, headers=None, timeout=None):
                called_urls.append(url)
                if "extract-results" in url:
                    return FakeResp(
                        {
                            "code": 0,
                            "data": {
                                "extract_result": [
                                    {"state": "done", "full_zip_url": "https://oss.test/p.zip"}
                                ]
                            },
                        }
                    )
                return FakeResp(content=zip_bytes)

        monkeypatch.setattr(converter.httpx, "Client", FakeClient)

        res_pub = DocumentConverter.convert_with_assets(
            b"%PDF-1.7\n%public", "pdf", "public.pdf", visibility="public"
        )
        assert res_pub.parser_used == "mineru_cloud_v4"
        assert "大理苍山" in res_pub.markdown
        assert len(called_urls) == 4

        called_urls.clear()
        res_int = DocumentConverter.convert_with_assets(
            b"%PDF-1.7\n%internal-test", "pdf", "internal.pdf", visibility="internal"
        )
        assert res_int.parser_used == "mineru_cloud_v4"
        assert len(called_urls) == 4
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("visibility", ["public", "internal"])
def test_local_mineru_pdf_and_docx_without_cloud_token(monkeypatch, visibility):
    """场景 2、3、7、8、11：local 模式无云端 Token 解析公开/内部 PDF 及 DOCX，返回 MD 与图片。"""
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("MINERU_MODE", "local")
    monkeypatch.setenv("MINERU_LOCAL_BASE_URL", "http://mineru.internal:8000")
    monkeypatch.setenv("MINERU_LOCAL_API_KEY", "local-secret-key")
    monkeypatch.setenv("MINERU_LOCAL_AUTH_HEADER", "X-API-Key")
    monkeypatch.setenv("MINERU_API_TOKEN", "")
    get_settings.cache_clear()
    try:
        img_bytes = _make_png(33, 48)
        zip_bytes = _make_mineru_zip(
            "# 内网文档\n![景点](images/spot.png)",
            {"images/spot.png": img_bytes},
        )
        captured: list[dict] = []

        class FakeResp:
            def __init__(self):
                self.status_code = 200
                self.headers = {"content-type": "application/zip"}
                self.content = zip_bytes

        class FakeClient:
            def __init__(self, *args, **kwargs):
                # 安全红线：本地适配器必须关闭重定向
                assert kwargs.get("follow_redirects") is False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, headers=None, data=None, files=None):
                captured.append({"url": url, "headers": headers, "data": data, "files": files})
                return FakeResp()

        monkeypatch.setattr(converter.httpx, "Client", FakeClient)

        res_pdf = DocumentConverter.convert_with_assets(
            b"%PDF-1.7\n%demo", "pdf", "guide.pdf", visibility=visibility
        )
        assert res_pdf.parser_used == "mineru_local_http"
        assert "内网文档" in res_pdf.markdown
        assert res_pdf.zip_images["images/spot.png"] == img_bytes
        assert captured[-1]["url"] == "http://mineru.internal:8000/file_parse"
        assert captured[-1]["headers"] == {"X-API-Key": "local-secret-key"}

        docx_bytes = wrap_txt_to_docx("大理班车时刻表")
        res_docx = DocumentConverter.convert_with_assets(
            docx_bytes, "docx", "bus.docx", visibility=visibility
        )
        assert res_docx.parser_used == "mineru_local_http"
        assert captured[-1]["files"]["files"][0] == "bus.docx"
    finally:
        get_settings.cache_clear()


def test_local_mineru_json_images_and_security_guards(monkeypatch):
    """场景 5、6、7：本地 JSON+Base64 图片解析、阻断重定向/外部图片 URL、不可用时零云端回退。"""
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("MINERU_MODE", "local")
    monkeypatch.setenv("MINERU_LOCAL_BASE_URL", "http://mineru:8000")
    monkeypatch.setenv("MINERU_API_TOKEN", "sk-should-never-be-called")
    get_settings.cache_clear()
    try:
        img_bytes = _make_png(44, 48)
        img_b64 = b64encode(img_bytes).decode()
        cloud_spy = MagicMock()
        monkeypatch.setattr(converter.CloudMinerUAdapter, "convert", cloud_spy)

        # 1) 本地 JSON 返回 md_content + Base64 images
        class JsonResp:
            def __init__(self):
                self.status_code = 200
                self.headers = {"content-type": "application/json"}
                self.content = b"{}"

            def json(self):
                return {
                    "results": {
                        "guide": {
                            "md_content": "# 丽江\n![玉龙雪山](images/snow.png)",
                            "images": {"snow.png": f"data:image/png;base64,{img_b64}"},
                        }
                    }
                }

        class OkClient:
            def __init__(self, *args, **kwargs):
                assert kwargs.get("follow_redirects") is False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, *args, **kwargs):
                return JsonResp()

        monkeypatch.setattr(converter.httpx, "Client", OkClient)
        res = DocumentConverter.convert_with_assets(b"%PDF-1.7\n%ok", "pdf", "guide.pdf")
        assert res.parser_used == "mineru_local_http"
        assert res.zip_images["images/snow.png"] == img_bytes
        cloud_spy.assert_not_called()

        # 2) 本地返回 302 重定向 -> 阻断，零云端调用
        class RedirectClient(OkClient):
            def post(self, *args, **kwargs):
                return SimpleNamespace(status_code=302, headers={"location": "https://evil.test"}, content=b"")

        monkeypatch.setattr(converter.httpx, "Client", RedirectClient)
        with pytest.raises(RuntimeError, match="重定向"):
            DocumentConverter.convert_with_assets(b"%PDF-1.7\n%redir", "pdf", "guide.pdf")
        cloud_spy.assert_not_called()

        # 3) 本地超时 -> 抛 TimeoutError（可重试），零云端回退
        class TimeoutClient(OkClient):
            def post(self, *args, **kwargs):
                raise httpx.ReadTimeout("local timeout")

        monkeypatch.setattr(converter.httpx, "Client", TimeoutClient)
        with pytest.raises(TimeoutError):
            DocumentConverter.convert_with_assets(b"%PDF-1.7\n%timeout", "pdf", "guide.pdf")
        cloud_spy.assert_not_called()

        # 4) 本地 503 不可用 -> 抛 RuntimeError（可重试），零云端回退
        class DownClient(OkClient):
            def post(self, *args, **kwargs):
                return SimpleNamespace(status_code=503, headers={}, content=b"unavailable")

        monkeypatch.setattr(converter.httpx, "Client", DownClient)
        with pytest.raises(RuntimeError, match="503"):
            DocumentConverter.convert_with_assets(b"%PDF-1.7\n%down", "pdf", "guide.pdf")
        cloud_spy.assert_not_called()
    finally:
        get_settings.cache_clear()


def test_local_mineru_timeout_retries_in_celery(monkeypatch):
    """场景 6：本地 MinerU 超时异常由 Celery 执行重试，最终成功。"""
    run_mock = AsyncMock(side_effect=[TimeoutError("本地 MinerU 解析超时"), {"status": "ready"}])
    monkeypatch.setattr(ingest_tasks, "_run", run_mock)
    res = ingest_tasks.ingest_document_task.apply(
        args=(31, 1, False, "tr_local_timeout"), throw=False
    ).get()
    assert res == {"status": "ready"}
    assert run_mock.await_count == 2


@pytest.mark.asyncio
async def test_metadata_sync_zero_reembed_omits_sparse_vector(monkeypatch):
    """元数据热同步保留原 dense_vector、省略 sparse_vector，并同步 Neo4j 品类/目的地与图片可见性。"""
    stored_row = {
        "chunk_id": "10_v1_0001",
        "dense_vector": [0.25] * 1024,
        "doc_id": 10,
        "version": 1,
        "visibility": "public",
        "category": "scenic",
        "destination_path": "/云南/大理",
        "valid_from_ts": 0,
        "valid_to_ts": 9999999999,
        "is_enabled": True,
        "doc_title": "旧标题",
        "section_title": "概览",
        "content": "大理古城",
        "image_keys": [],
    }

    class FakeIter:
        def __init__(self):
            self.done = False

        def next(self):
            if self.done:
                return []
            self.done = True
            return [dict(stored_row)]

        def close(self):
            return None

    milvus_client = MagicMock()
    milvus_client.query_iterator.return_value = FakeIter()
    milvus_client.upsert.return_value = {"upsert_count": 1}
    monkeypatch.setattr(metadata_sync_service, "get_milvus_client", lambda: milvus_client)

    neo4j_result = AsyncMock()
    neo4j_result.single.return_value = {"written": 3}
    neo4j_session = AsyncMock()
    neo4j_session.run.return_value = neo4j_result
    neo4j_driver = MagicMock()
    neo4j_driver.session.return_value.__aenter__.return_value = neo4j_session
    monkeypatch.setattr(metadata_sync_service, "get_neo4j_driver", lambda: neo4j_driver)

    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(rowcount=2)
    doc = KbDocument(
        id=10,
        title="新标题",
        destination_id=8,
        destination_path="/云南/丽江",
        category="food",
        visibility="internal",
        valid_from=date(2026, 12, 21),
        valid_to=date(2027, 1, 1),
        current_version=1,
        minio_object_key="10/v1/a.md",
        file_ext="md",
        file_size=10,
        parse_status="ready",
        is_enabled=1,
        is_deleted=0,
        created_by=1,
        updated_by=1,
    )

    res = await MetadataSyncService.sync_document_metadata(db, doc, 1)
    assert (res.milvus_updated, res.neo4j_updated, res.images_updated) == (1, 3, 2)
    upserted = milvus_client.upsert.call_args.args[1][0]
    assert "sparse_vector" not in upserted
    assert upserted["visibility"] == "internal"
    assert upserted["category"] == "food"
    assert upserted["destination_path"] == "/云南/丽江"
    neo_kwargs = neo4j_session.run.call_args.kwargs
    assert neo_kwargs["visibility"] == "internal" and neo_kwargs["category"] == "food"
    assert neo_kwargs["destination_path"] == "/云南/丽江"


@pytest.mark.asyncio
async def test_delete_document_assets_cleans_all_stores(monkeypatch):
    """软删除异步清理校验 is_deleted=1 后清理 Milvus/Neo4j/三桶 MinIO 并递增 epoch。"""
    @asynccontextmanager
    async def fake_lock(_doc_id):
        yield

    db = AsyncMock()
    db.get.return_value = SimpleNamespace(id=99, is_deleted=1)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db

    del_vec = AsyncMock()
    del_graph = AsyncMock()
    del_prefix = AsyncMock(return_value=2)
    bump = AsyncMock(return_value=True)

    monkeypatch.setattr(cleanup, "doc_distributed_lock", fake_lock)
    monkeypatch.setattr(cleanup, "get_session_factory", lambda: factory)
    monkeypatch.setattr(cleanup.VectorWriter, "delete_by_doc", del_vec)
    monkeypatch.setattr(cleanup, "GraphWriter", lambda: SimpleNamespace(delete_by_doc=del_graph))
    monkeypatch.setattr(cleanup, "remove_objects_by_prefix", del_prefix)
    monkeypatch.setattr(cleanup, "bump_qa_cache_epoch", bump)

    assert await cleanup.delete_document_assets(99) is True
    del_vec.assert_awaited_once_with(99)
    del_graph.assert_awaited_once_with(99)
    assert del_prefix.await_count == 3
    bump.assert_awaited_once()


def test_m03_all_15_routes_registered_and_batch_partial_success(phase1_api, monkeypatch):
    """确认 M03 全部 15 个 REST 端点已挂载，批量上传支持部分成功并统一错误文案。"""
    route_paths = {(tuple(r.methods), r.path) for r in b_docs.router.routes}
    assert len(route_paths) == 15

    client, db, _ = phase1_api
    headers = _auth(db, "editor")
    actor = db.get.return_value
    db.get.side_effect = [
        actor,
        SimpleNamespace(is_enabled=1, path="/云南/大理"),
        SimpleNamespace(is_enabled=1, path="/云南/大理"),
    ]

    async def flush():
        doc = db.add.call_args.args[0]
        doc.id, doc.current_version, doc.parse_status, doc.is_enabled = 50, 1, "pending", 1

    async def refresh(doc, *, attribute_names):
        doc.created_at = datetime(2026, 12, 21, 10, 0)

    db.flush.side_effect = flush
    db.refresh.side_effect = refresh
    monkeypatch.setattr(document_service, "put_object_bytes", AsyncMock())
    monkeypatch.setattr(ingest_tasks, "get_settings", lambda: SimpleNamespace(TASK_DISPATCH_MODE="celery"))
    monkeypatch.setattr(
        ingest_tasks.ingest_document_task,
        "apply_async",
        MagicMock(return_value=SimpleNamespace(id="batch-task-1")),
    )

    resp = client.post(
        "/api/v1/b/documents/batch",
        data={"destination_id": "7", "category": "scenic", "visibility": "public"},
        files=[
            ("files", ("攻略.md", b"# OK\ncontent")),
            ("files", ("坏文件.mp4", b"not-allowed")),
        ],
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert (data["total"], data["succeeded"], data["failed"]) == (2, 1, 1)
    assert data["results"][1]["error_code"] == 40002
    assert data["results"][1]["error_msg"] == UPLOAD_FORMAT_ERROR_MSG


def test_celery_beat_tasks_registered_on_maintenance_queue():
    """确认 Beat 定时巡检任务与 4 个入库/维护任务均已正确注册到对应队列。"""
    app = celery_app.celery_app
    assert "app.tasks.beat_tasks" in app.conf.include
    assert beat_tasks.check_expired_documents_task.name in app.tasks
    assert beat_tasks.reap_stale_processing_tasks.name in app.tasks
    assert app.conf.beat_schedule["daily-expiry-check"]["options"]["queue"] == "maintenance_queue"
    assert app.conf.beat_schedule["reap-stale-processing-tasks"]["options"]["queue"] == "maintenance_queue"
