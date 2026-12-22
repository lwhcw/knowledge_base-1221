"""M03 首次上传与版本替换回归，覆盖 B 端权限、校验和派发时序。"""

from contextlib import asynccontextmanager
from datetime import date, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.security import create_access_token
from app.schemas.document import DocumentUploadResp
from app.services import document_service
from app.services.document_service import DocumentService
from app.tasks import ingest_tasks

_PATH = "/api/v1/b/documents"
_FORM = {"destination_id": "7", "category": "traffic", "visibility": "internal"}


def _auth(db, role: str) -> dict[str, str]:
    """签发测试 JWT，使用模拟数据库中匹配的实时用户角色。"""
    db.get.return_value = SimpleNamespace(id=5, username="tester", role=role, status=1)
    token, *_ = create_access_token(5, "tester", role)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("role", "extra_form", "filename", "content", "expected"),
    [
        ("staff", {}, "route.md", b"itinerary", 40302),
        ("editor", {"tags": '{"bad": true}'}, "route.md", b"itinerary", 40001),
        ("editor", {"tags": "null"}, "route.md", b"itinerary", 40001),
        ("editor", {"valid_from": "2026-12-22", "valid_to": "2026-12-21"}, "route.md", b"x", 40003),
        ("editor", {}, "route.pdf", b"fake", 40002),
        ("editor", {}, "route.md", b"invalid\0file", 40002),
    ],
)
def test_upload_rejects_invalid_or_unauthorized_requests(
    phase1_api,
    role,
    extra_form,
    filename,
    content,
    expected,
):
    """无权或无效的上传在写入 MySQL 前返回对应业务错误。"""
    client, db, _ = phase1_api
    response = client.post(
        _PATH,
        data={**_FORM, **extra_form},
        files={"file": (filename, content)},
        headers=_auth(db, role),
    )
    assert response.status_code == expected // 100
    assert response.json()["code"] == expected
    db.add.assert_not_called()


def test_upload_uses_form_and_returns_task_id(phase1_api, monkeypatch):
    """有效表单保留 tags 的结构以及由鉴权与请求链路提供的上下文。"""
    client, db, _ = phase1_api
    upload = AsyncMock(
        return_value=DocumentUploadResp(
            id=10,
            title="交通",
            destination_id=7,
            destination_path="/云南",
            category="traffic",
            tags=["接驳"],
            visibility="internal",
            valid_from=date(2026, 12, 21),
            valid_to=None,
            current_version=1,
            parse_status="pending",
            is_enabled=True,
            task_id="test-task",
            created_at=datetime.fromisoformat("2026-12-21T09:00:00+08:00"),
        )
    )
    monkeypatch.setattr(DocumentService, "upload_single", upload)
    response = client.post(
        _PATH,
        data={**_FORM, "tags": '["接驳"]'},
        files={"file": ("交通.md", b"# travel")},
        headers=_auth(db, "editor"),
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["task_id"] == "test-task"
    _, meta, user_id, _, trace_id = upload.await_args.args
    assert meta.tags == ["接驳"] and meta.visibility == "internal" and user_id == 5
    assert trace_id == payload["trace_id"]


def test_upload_commits_before_publishing(phase1_api, monkeypatch):
    """上传在事务中写入原文引用、版本和审计，提交后才向 Worker 发消息。"""
    client, db, _ = phase1_api
    headers = _auth(db, "editor")
    actor = db.get.return_value
    db.get.side_effect = [actor, SimpleNamespace(is_enabled=1, path="/云南")]

    async def flush():
        """模拟 MySQL 生成主键和插入默认状态。"""
        doc = db.add.call_args.args[0]
        doc.id, doc.current_version, doc.parse_status, doc.is_enabled = 12, 1, "pending", 1

    async def refresh(doc, *, attribute_names):
        """模拟 MySQL 返回服务端默认的创建时间。"""
        assert attribute_names == ["created_at"]
        doc.created_at = datetime(2026, 12, 21, 9, 0)

    def publish(*args, **kwargs):
        """确认派发前已经提交，返回测试 Celery 任务 ID。"""
        db.commit.assert_awaited_once()
        raw_store.assert_awaited_once()
        return SimpleNamespace(id="queued-id")

    db.flush.side_effect = flush
    db.refresh.side_effect = refresh
    raw_store = AsyncMock()
    enqueue = Mock(side_effect=publish)
    monkeypatch.setattr(document_service, "put_object_bytes", raw_store)
    monkeypatch.setattr(ingest_tasks, "get_settings", lambda: SimpleNamespace(TASK_DISPATCH_MODE="celery"))
    monkeypatch.setattr(ingest_tasks.ingest_document_task, "apply_async", enqueue)
    response = client.post(
        _PATH,
        data=_FORM,
        files={"file": ("路线.MD", b"# Travel\n\nBus route")},
        headers=headers,
    )
    assert response.status_code == 200
    result = response.json()
    assert result["data"]["created_at"] == "2026-12-21T09:00:00+08:00"
    assert result["data"]["parse_status"] == "pending"
    enqueue.assert_called_once_with((12, 1, False, result["trace_id"]), queue="ingest_queue")
    _, version_call, audit_call = db.add.call_args_list
    assert version_call.args[0].minio_object_key == "12/v1/路线.md"
    assert audit_call.args[0].action == "doc_upload"


@pytest.mark.parametrize("suffix", ["", "/markdown", "/chunks", "/images"])
def test_document_previews_require_b_authentication(phase1_api, suffix):
    """所有 B 端预览入口均要求有效 B 端身份。"""
    client, _, _ = phase1_api
    response = client.get(f"{_PATH}/10{suffix}")
    assert response.status_code == 401
    assert response.json()["code"] == 40101


@pytest.mark.parametrize(
    "role, in_progress, expected",
    [
        ("staff", None, 403),
        ("editor", 2, 409),
        ("editor", None, 200),
    ],
)
def test_version_upload_keeps_old_version_live(
    phase1_api, monkeypatch, role, in_progress, expected
):
    """替换入口限制角色和并发，成功时仅提交新流水并在提交后派发。"""
    client, db, _ = phase1_api
    headers = _auth(db, role)
    raw = b"# Ticket\n100 yuan"
    doc = SimpleNamespace(is_deleted=0, current_version=1, parse_status="ready")
    db.get.side_effect = [db.get.return_value, doc]
    db.scalar.side_effect = [
        in_progress,
        2,
        SimpleNamespace(version=1, status="active", file_hash=sha256(raw).hexdigest()),
    ]

    @asynccontextmanager
    async def lock(doc_id):
        """以固定测试文档模拟获得文档互斥锁。"""
        assert doc_id == 12
        yield

    async def refresh(record, *, attribute_names):
        """模拟数据库填写新版本的创建时间。"""
        assert attribute_names == ["created_at"]
        record.created_at = datetime(2026, 12, 21, 9, 0)

    def publish(*args, **kwargs):
        """确认任务消费前已经提交待处理版本。"""
        db.commit.assert_awaited_once()
        return SimpleNamespace(id="queued-replacement")

    db.refresh.side_effect = refresh
    put = AsyncMock()
    enqueue = Mock(side_effect=publish)
    monkeypatch.setattr(document_service, "put_object_bytes", put)
    monkeypatch.setattr(document_service, "doc_distributed_lock", lock)
    monkeypatch.setattr(ingest_tasks, "get_settings", lambda: SimpleNamespace(TASK_DISPATCH_MODE="celery"))
    monkeypatch.setattr(ingest_tasks.ingest_document_task, "apply_async", enqueue)
    response = client.post(
        f"{_PATH}/12/versions",
        headers=headers,
        data={"remark": "票价更新"},
        files={"file": ("门票.MD", raw)},
    )
    assert response.status_code == expected
    assert vars(doc) == {"is_deleted": 0, "current_version": 1, "parse_status": "ready"}
    if expected != 200:
        assert response.json()["code"] == (40302 if role == "staff" else 40902)
        put.assert_not_awaited()
        enqueue.assert_not_called()
        return
    payload = response.json()
    assert payload["data"]["version"] == 3  # 上一最高版本可以是失败流水，版本号不可复用。
    assert payload["data"]["task_id"] == "queued-replacement"
    assert payload["data"]["warning"] == "文件内容与当前版本一致"
    record, audit = (call.args[0] for call in db.add.call_args_list)
    assert record.minio_object_key == "12/v3/门票.md" and record.status == "pending"
    assert audit.action == "doc_replace" and audit.detail["remark"] == "票价更新"
    enqueue.assert_called_once_with((12, 3, True, payload["trace_id"]), queue="ingest_queue")
