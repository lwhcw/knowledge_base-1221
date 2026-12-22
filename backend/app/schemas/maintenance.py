"""M03 维护契约，导出操作类型、限定版本的请求和逐文档巡检报告。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import BusinessError, ErrorCode

Operation = Literal["inspect", "rebuild", "cleanup"]
PositiveId = Annotated[int, Field(strict=True, gt=0)]


class Target(BaseModel):
    """指定用户勾选时看到的文档版本，避免排队期间误操作新版本。"""

    model_config = ConfigDict(extra="forbid")
    doc_id: PositiveId
    version: PositiveId


class MaintenanceRequest(BaseModel):
    """接收选中记录和清理确认文字，不允许传入角色或全选标志。"""

    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(default_factory=list, max_length=100)
    confirmation: str = ""

    def validate_operation(self, operation: Operation) -> None:
        """拒绝空写入、重复 ID、未确认清理和巡检范围歧义，返回 40001。"""
        if (operation == "inspect") != (not self.targets):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "巡检查全部，写操作须选择文档")
        if len({item.doc_id for item in self.targets}) != len(self.targets):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "文档不能重复")
        if operation == "cleanup" and self.confirmation != "确认清理":
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "请输入确认清理")


class Item(Target):
    """单份文档的核验或操作结果，未知的实测值保留为空。"""

    title: str = ""
    status: Literal["ok", "warning", "failed", "skipped"] = "ok"
    expected_chunks: int | None = None
    actual_chunks: int | None = None
    edges: int | None = None
    issues: list[str] = Field(default_factory=list)


class Report(BaseModel):
    """可供轮询的七天任务报告，仅含统计与诊断信息。"""

    job_id: str = Field(default_factory=lambda: uuid4().hex)
    operation: Operation
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    created_at: datetime = Field(default_factory=lambda: datetime.now(ZoneInfo("Asia/Shanghai")))
    total: int = 0
    items: list[Item] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
