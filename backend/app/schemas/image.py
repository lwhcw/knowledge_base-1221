"""M07 图片代理 DTO，导出批量签名请求、返回项及响应。"""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.core.security import ImageSignPurpose, Visibility

IMAGE_KEY_PATTERN = r"^[a-zA-Z0-9_-]{8,64}$"
ImageKey = Annotated[str, StringConstraints(pattern=IMAGE_KEY_PATTERN)]


class ImageSignBatchRequest(BaseModel):
    """接收至多 50 个图片 Key 与所需签名用途。"""

    image_keys: list[ImageKey] = Field(min_length=1, max_length=50)
    purpose: ImageSignPurpose = "online"


class ImageSignItem(BaseModel):
    """描述已授权的图片 URL 及签名有效期。"""

    image_key: str
    visibility: Visibility
    url: str
    expires_at: int | None


class ImageSignBatchResponse(BaseModel):
    """返回本次批次可签发的图片 URL。"""

    items: list[ImageSignItem]
