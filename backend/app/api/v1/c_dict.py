"""M02 C 端字典路由，导出公开目的地树和启用品类标签。"""

from fastapi import APIRouter, Depends

from app.core.deps import DbSessionDep, get_c_context
from app.core.response import ApiResponse, ok
from app.schemas.dict import CategoryMetaResponse, PublicDestinationTreeNode
from app.services.dict_service import DictService

router = APIRouter(prefix="/c/dict", tags=["C-Dict"], dependencies=[Depends(get_c_context)])


@router.get("/destinations/tree", response_model=ApiResponse[list[PublicDestinationTreeNode]])
async def get_destination_tree(db=DbSessionDep):
    """返回启用且祖先可见的目的地节点。"""
    return ok(await DictService.get_destination_tree(db, include_disabled=False))


@router.get("/categories", response_model=ApiResponse[list[CategoryMetaResponse]])
async def get_categories(db=DbSessionDep):
    """返回固定品类及其启用的标签。"""
    return ok(await DictService.get_categories_with_tags(db, include_disabled=False))
