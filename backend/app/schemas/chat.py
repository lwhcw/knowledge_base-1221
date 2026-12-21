"""M05 智能问答引擎请求与 SSE 事件体 Schema 模块。

所属模块：M05 智能问答引擎（Schema 层，对应 docs/specs/M05 §3）
核心职责：
    - 定义 C 端与 B 端流式问答请求 DTO（`CChatRequest`、`BChatRequest`），
      强制校验 `query` 长度、`category` 枚举、`visibility_filter` 枚举及 `web_search_enabled` 默认开启。
    - 定义标准化引用项（`CitationItem`）与 5 类 SSE 事件载荷（`status` / `meta` / `delta` / `done` / `error`），
      保证双端流式协议严格符合红线 4 契约。
核心对外导出：
    - `CChatRequest`
    - `BChatRequest`
    - `CitationItem`
    - `SSEStatusEvent` / `SSEMetaEvent` / `SSEDeltaEvent` / `SSEDoneEvent` / `SSEErrorEvent`
"""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

CategoryLiteral = Literal["traffic", "scenic", "route", "food", "hotel"]
VisibilityFilterLiteral = Literal["all", "public", "internal"]
IntentLiteral = Literal["chitchat", "travel_qa", "realtime"]
SourceTypeLiteral = Literal["kb", "web", "hybrid", "none"]


class CChatRequest(BaseModel):
    """C 端流式问答请求体（`POST /api/v1/c/chat/completions`）。

    注意：`session_id` 仅表示聊天会话 ID，绝不替代请求头 `X-Session-Id` 派生的访客凭证 `visitor_id`；
    C 端不接受任何前端可见性参数，服务端强制锁定 `effective_scope=["public"]`。
    """

    session_id: str | None = Field(default=None, max_length=64, description="聊天会话 ID，缺省时服务端自动新建")
    query: str = Field(..., description="用户问题，去首尾空白后 1..1000 字符")
    destination_path: str | None = Field(default=None, max_length=256, description="目的地路径前缀，如 /云南/大理")
    category: CategoryLiteral | None = Field(default=None, description="五大旅游品类筛选")
    web_search_enabled: bool = Field(default=True, description="是否允许 MCP 联网补充，默认开启")
    strict_verify: bool = Field(
        default=False,
        description="前端点击「基于来源重新核对」时传 true，绕过热点缓存并启用严格逐条核对模式",
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        """去除首尾空白并校验非空及长度不超过 1000 字。"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("问题内容不能为空")
        if len(cleaned) > 1000:
            raise ValueError("问题内容不能超过 1000 字符")
        return cleaned

    @field_validator("destination_path")
    @classmethod
    def normalize_destination_path(cls, value: str | None) -> str | None:
        """标准化目的地路径：去除末尾冗余斜杠，空白视为未指定。"""
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        return cleaned or None


class BChatRequest(CChatRequest):
    """B 端内部流式问答请求体（`POST /api/v1/b/chat/completions`）。

    在 `CChatRequest` 基础上新增 `visibility_filter`，供 B 端仅在自身权限范围内收窄视角
    （如传 `public` 模拟 C 端游客视角），不可突破服务端鉴权边界。
    """

    visibility_filter: VisibilityFilterLiteral = Field(
        default="all",
        description="B 端可见性收窄过滤器：all | public | internal",
    )


class CitationItem(BaseModel):
    """统一引用来源条目（兼容知识库切片 `kb` 与 MCP 联网结果 `web`）。"""

    index: int = Field(..., ge=1, description="正文中对应的 [n] 角标序号，从 1 开始")
    source: Literal["kb", "web"] = Field(..., description="引用来源类型")
    # 知识库来源字段
    doc_id: int | None = None
    version: int | None = None
    doc_title: str | None = None
    visibility: str | None = None
    category: str | None = None
    destination_path: str | None = None
    section_title: str | None = None
    chunk_id: str | None = None
    image_keys: list[str] = Field(default_factory=list)
    # 联网来源字段
    title: str | None = None
    url: str | None = None
    domain: str | None = None
    published_at: str | None = None
    # 公共字段
    snippet: str = ""
    score: float | None = None


class SSEStatusEvent(BaseModel):
    """SSE `status` 事件载荷：向前端反馈当前推理阶段提示。"""

    stage: Literal["routing", "retrieving", "web_searching", "generating", "checking"]
    message: str


class SSEMetaEvent(BaseModel):
    """SSE `meta` 事件载荷：正文流式输出前下发消息元数据与引用列表。"""

    message_id: str
    session_id: str
    intent: IntentLiteral
    source_type: SourceTypeLiteral
    citations: list[dict] = Field(default_factory=list)


class SSEDeltaEvent(BaseModel):
    """SSE `delta` 事件载荷：流式增量文本片段。"""

    content: str


class SSEDoneEvent(BaseModel):
    """SSE `done` 事件载荷：正常结束标志与尾随自校验结果（与 `error` 严格互斥）。"""

    message_id: str
    latency_ms: int
    self_check_passed: bool = True
    verification_warning: str | None = None


class SSEErrorEvent(BaseModel):
    """SSE `error` 事件载荷：建流后异常终止事件（与 `done` 严格互斥）。"""

    code: int
    message: str
    trace_id: str
