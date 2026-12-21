"""M02 字典离线验收，覆盖层级规则、目的地树与写入权限。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.core.security import create_access_token
from app.services.dict_service import DictService


def test_public_tree_pruning_and_visitor_header(phase1_api):
    """C 端回传访客凭证并剪掉禁用父级下的全部后代。"""
    client, db, _ = phase1_api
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


def test_create_destination_enforces_parent_level(phase1_api):
    """管理员可进入目的地写路由，省节点不能直接挂景区。"""
    client, db, _ = phase1_api
    token, _, _ = create_access_token(1, "admin", "admin")
    db.get.side_effect = [
        SimpleNamespace(id=1, username="admin", role="admin", status=1),
        SimpleNamespace(id=2, level="province", path="/云南"),
    ]
    response = client.post(
        "/api/v1/b/dict/destinations",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "大理古城", "level": "scenic", "parent_id": 2},
    )
    assert (response.status_code, response.json()["code"]) == (400, 40001)
    db.add.assert_not_called()


def test_staff_cannot_write_dictionary(phase1_api):
    """B 端 staff 访问写路由时返回 40302。"""
    client, db, _ = phase1_api
    token, _, _ = create_access_token(1, "staff", "staff")
    db.get.return_value = SimpleNamespace(id=1, username="staff", role="staff", status=1)
    response = client.post(
        "/api/v1/b/dict/destinations",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "云南", "level": "province"},
    )
    assert (response.status_code, response.json()["code"]) == (403, 40302)
