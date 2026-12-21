"""M02 目的地与品类标签读写 DTO，含 C 端轻量树。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.auth import Status

Level = Literal["province", "city", "scenic"]
Category = Literal["traffic", "scenic", "route", "food", "hotel"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class DestinationUpdateRequest(BaseModel):
    """校验目的地可编辑字段，禁止移动节点或更改层级。"""

    model_config = ConfigDict(extra="forbid")
    name: Name
    aliases: list[str] | None = None
    sort_order: int = 0
    is_enabled: Status = 1

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """拒绝会改变路径层级的名称。"""
        if "/" in value:
            raise ValueError("目的地名称不得包含 /")
        return value


class DestinationCreateRequest(DestinationUpdateRequest):
    """在可编辑属性之外接收新节点层级与父节点。"""

    parent_id: int | None = Field(default=None, gt=0)
    level: Level


class DestinationItemResponse(DestinationCreateRequest):
    """返回目的地详情字段，服务端生成路径与 ID。"""

    model_config = ConfigDict(from_attributes=True)
    id: int
    path: str
    aliases: list[str] = Field(default_factory=list)

    @field_validator("aliases", mode="before")
    @classmethod
    def normalize_null_aliases(cls, value):
        """将存量 NULL 别名归一为空列表。"""
        return value or []


class DestinationTreeNode(DestinationItemResponse):
    """带子节点的 B 端目的地树节点。"""

    children: list["DestinationTreeNode"] = Field(default_factory=list)


class PublicDestinationTreeNode(BaseModel):
    """C 端树节点，仅开放筛选所需字段。"""

    model_config = ConfigDict(from_attributes=True)
    id: int
    parent_id: int | None
    name: str
    level: Level
    path: str
    sort_order: int
    children: list["PublicDestinationTreeNode"]


class DestinationListQuery(BaseModel):
    """描述 B 端目的地列表筛选与分页。"""

    parent_id: int | None = None
    level: Level | None = None
    keyword: str | None = None
    is_enabled: Status | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=100)


class CategoryTagUpdateRequest(BaseModel):
    """校验标签变更字段，禁止修改所属品类。"""

    model_config = ConfigDict(extra="forbid")
    tag_name: Name
    sort_order: int = 0
    is_enabled: Status = 1


class CategoryTagCreateRequest(CategoryTagUpdateRequest):
    """接收标签属性和所属固定品类。"""

    category: Category


class CategoryTagResponse(CategoryTagCreateRequest):
    """返回品类标签及 ID。"""

    model_config = ConfigDict(from_attributes=True)
    id: int


class CategoryMetaResponse(BaseModel):
    """返回固定品类的展示元数据与标签列表。"""

    code: Category
    name: str
    sort_order: int
    tags: list[CategoryTagResponse]
