"""M02 B 端字典路由，导出目的地树、分页及目的地和子标签管理接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.deps import DbSessionDep, get_b_context, require_roles
from app.core.response import ApiResponse, PageData, ok
from app.schemas.dict import (
    CategoryMetaResponse,
    CategoryTagCreateRequest,
    CategoryTagResponse,
    CategoryTagUpdateRequest,
    DestinationCreateRequest,
    DestinationItemResponse,
    DestinationListQuery,
    DestinationTreeNode,
    DestinationUpdateRequest,
)
from app.services.dict_service import DictService

router = APIRouter(prefix="/b/dict", tags=["B-Dict"])
_read = Depends(get_b_context)
_write = Depends(require_roles("admin", "editor"))


@router.get("/destinations/tree", response_model=ApiResponse[list[DestinationTreeNode]])
async def get_destination_tree(
    include_disabled: bool = True, keyword: str | None = None, db=DbSessionDep, ctx=_read
):
    """返回可筛选且含祖先的完整目的地树。"""
    return ok(
        await DictService.get_destination_tree(
            db, include_disabled=include_disabled, keyword=keyword
        )
    )


@router.get("/destinations", response_model=ApiResponse[PageData[DestinationItemResponse]])
async def list_destinations(
    query: Annotated[DestinationListQuery, Query()], db=DbSessionDep, ctx=_read
):
    """分页查询目的地节点。"""
    return ok(await DictService.list_destinations(db, query))


@router.post("/destinations", response_model=ApiResponse[DestinationItemResponse])
async def create_destination(body: DestinationCreateRequest, db=DbSessionDep, ctx=_write):
    """新增目的地节点并返回生成的路径。"""
    return ok(await DictService.create_destination(db, body, ctx))


@router.put("/destinations/{id}", response_model=ApiResponse[DestinationItemResponse])
async def update_destination(id: int, body: DestinationUpdateRequest, db=DbSessionDep, ctx=_write):
    """编辑目的地并级联路径变更。"""
    return ok(await DictService.update_destination(db, id, body, ctx))


@router.delete("/destinations/{id}", response_model=ApiResponse[None])
async def delete_destination(id: int, db=DbSessionDep, ctx=_write):
    """在无后代及文档引用时删除目的地。"""
    await DictService.delete_destination(db, id, ctx)
    return ok()


@router.get("/categories", response_model=ApiResponse[list[CategoryMetaResponse]])
async def get_categories(include_disabled: bool = True, db=DbSessionDep, ctx=_read):
    """返回固定业务品类与子标签。"""
    return ok(await DictService.get_categories_with_tags(db, include_disabled=include_disabled))


@router.post("/category-tags", response_model=ApiResponse[CategoryTagResponse])
async def create_tag(body: CategoryTagCreateRequest, db=DbSessionDep, ctx=_write):
    """新增固定品类下的标签。"""
    return ok(await DictService.create_category_tag(db, body, ctx))


@router.put("/category-tags/{id}", response_model=ApiResponse[CategoryTagResponse])
async def update_tag(id: int, body: CategoryTagUpdateRequest, db=DbSessionDep, ctx=_write):
    """修改指定的品类标签。"""
    return ok(await DictService.update_category_tag(db, id, body, ctx))


@router.delete("/category-tags/{id}", response_model=ApiResponse[None])
async def delete_tag(id: int, db=DbSessionDep, ctx=_write):
    """删除指定的品类标签。"""
    await DictService.delete_category_tag(db, id, ctx)
    return ok()
