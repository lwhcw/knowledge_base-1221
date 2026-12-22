"""全局应用配置模块。

所属模块：Phase 0 公共基础（对应 docs/specs/00 第 3 节环境变量规范）。
核心职责：
- 通过 pydantic-settings 统一从环境变量及 `.env` 文件加载应用、五库存储、模型适配层、
  文档分块、MCP 联网搜索与限流参数，禁止在业务代码中硬编码端点、密钥或阈值。
- 保证「开发云端 → 生产本地」仅通过修改配置即可零代码切换。
核心对外导出：
- `Settings`：强类型全局配置模型。
- `get_settings()`：带进程级缓存的配置单例获取函数。
"""

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局应用配置模型。

    所有运行期配置项均通过环境变量或 `.env` 文件注入，默认值仅用于本地开发兜底。
    生产环境必须通过 `.env` 或容器环境变量覆盖密钥、连接串与模型凭证。
    """

    # 同时兼容 backend/.env 与 deploy/.env，extra="ignore" 避免共享 .env 中的前端/部署变量导致启动报错
    model_config = SettingsConfigDict(
        env_file=(".env", "../deploy/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        # 云端凭证缺失时只报告配置错误，避免异常文本附带其他服务的密钥。
        hide_input_in_errors=True,
    )

    # ---------- 应用基础 ----------
    APP_ENV: Literal["dev", "prod", "test"] = "dev"
    APP_PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    JWT_SECRET_KEY: str = "change-me-to-a-strong-32-char-secret"
    JWT_ALGORITHM: Literal["HS256"] = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440
    IMAGE_SIGN_TTL_SECONDS: int = 300
    INIT_ADMIN_USERNAME: str = "admin"
    INIT_ADMIN_PASSWORD: str = "Admin@123456"
    INIT_ADMIN_DISPLAY_NAME: str = "系统管理员"

    # ---------- MySQL ----------
    MYSQL_DSN: str = "mysql+aiomysql://travel_kb:travel_kb_pass@localhost:3306/travel_kb?charset=utf8mb4"

    # ---------- Milvus 2.5+ ----------
    MILVUS_URI: str = "http://localhost:19530"
    MILVUS_COLLECTION: str = "travel_kb_chunks"
    MILVUS_TOKEN: str = ""

    # ---------- Neo4j 5.x ----------
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = "travel_kb_neo4j"

    # ---------- MongoDB 7.x ----------
    MONGO_URI: str = "mongodb://localhost:27017"
    MONGO_DB: str = "travel_kb"

    # ---------- MinIO ----------
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin123"
    MINIO_SECURE: bool = False
    MINIO_BUCKET_RAW: str = "kb-raw-docs"
    MINIO_BUCKET_MD: str = "kb-parsed-md"
    MINIO_BUCKET_IMAGES: str = "kb-images"

    # ---------- Redis & Celery ----------
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    # 异步任务派发模式：生产推荐 celery（双队列持久化）；本机开发可设 local_inprocess 免启动独立 Worker
    TASK_DISPATCH_MODE: Literal["celery", "local_inprocess"] = "celery"

    # ---------- 模型适配层 ----------
    LLM_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "qwen-plus"
    LLM_LIGHT_MODEL: str = "qwen-turbo"
    LLM_KG_MODEL: str = "qwen-plus"
    LLM_TIMEOUT_SECONDS: int = 60
    LLM_LIGHT_TIMEOUT_SECONDS: int = 15
    LLM_KG_TIMEOUT_SECONDS: int = 90

    EMBED_PROVIDER: Literal["openai_compat", "local_inprocess"] = "openai_compat"
    EMBED_BASE_URL: str = "http://localhost:8001/v1"
    EMBED_API_KEY: str = "local"
    EMBED_MODEL: str = "BAAI/bge-m3"
    EMBED_LOCAL_MODEL_PATH: str = ""
    EMBED_LOCAL_DEVICE: Literal["auto", "cuda", "cpu"] = "auto"
    EMBED_VERSION: str = "v1.0"
    EMBED_DIM: int = 1024
    EMBED_QUERY_TIMEOUT_SECONDS: int = 10
    EMBED_BATCH_TIMEOUT_SECONDS: int = 30

    RERANK_PROVIDER: Literal["dashscope", "local_compat"] = "dashscope"
    RERANK_BASE_URL: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    RERANK_API_KEY: str = ""
    RERANK_MODEL: str = "qwen3.7-text-rerank"
    RERANK_TIMEOUT_SECONDS: int = 15
    RERANK_APPLY_SIGMOID: bool = False
    # Reranker 命中阈值：最高分低于该值时判定未命中，防止低相关片段喂给 LLM 产生幻觉（红线 5）
    RERANK_THRESHOLD: float = 0.35
    # Reranker 不可用降级时，使用主路稠密余弦最高分判据替代硬编码固定命中分（D5）
    RERANK_FALLBACK_DENSE_THRESHOLD: float = 0.60
    # 高置信命中直出阈值：达到该分值时跳过同步自校验，保障 TTFT <= 2.5s（红线 5）
    SELF_CHECK_SKIP_THRESHOLD: float = 0.75

    # ---------- 文档转换与分块（云端 MinerU API v4 + 独立部署内网 MinerU HTTP 服务） ----------
    # 未指定模式时仅开发环境默认使用云端，测试和生产环境保留内网解析。
    MINERU_MODE: Literal["cloud", "local"] = "local"
    # 独立部署的内网 MinerU HTTP 服务基地址（支持容器服务名如 http://mineru:8000 或内网 IP）
    MINERU_LOCAL_BASE_URL: str = "http://mineru:8000"
    # 可选：内网 MinerU 鉴权令牌与请求头名（未开启鉴权可留空）
    MINERU_LOCAL_API_KEY: str = ""
    MINERU_LOCAL_AUTH_HEADER: str = "Authorization"
    # 可选：本地 mineru-api 推理后端（如 pipeline / vlm-transformers）
    MINERU_LOCAL_BACKEND: str = "pipeline"
    # 云端 MinerU API v4 配置（仅 MINERU_MODE=cloud 时校验必填，local 模式无需云端 Token）
    MINERU_API_BASE_URL: str = "https://mineru.net/api/v4"
    MINERU_API_TOKEN: str = ""
    MINERU_MODEL_VERSION: str = "vlm"  # 云端模型版本：vlm / pipeline
    MINERU_IS_OCR: bool = True         # 开启 OCR 以兼容扫描版价目表/导览 PDF
    MINERU_ENABLE_TABLE: bool = True   # 开启表格结构识别（门票/酒店/班车时刻表）
    MINERU_ENABLE_FORMULA: bool = False  # 旅游资料默认关闭公式识别，防止符号被误转为 LaTeX
    MINERU_LANGUAGE: str = "ch"        # 文档主语言（ch / en / auto）
    MINERU_POLL_INTERVAL_SECONDS: int = 3
    MINERU_TIMEOUT_SECONDS: int = 180
    INGEST_CHUNK_SIZE: int = 700
    INGEST_CHUNK_OVERLAP: int = 100
    INGEST_MAX_TABLE_CHARS: int = 3000

    # ---------- MCP 联网搜索 ----------
    MCP_SEARCH_ENABLED: bool = True
    MCP_SEARCH_PROVIDER: Literal["bocha", "zhipu", "tavily", "custom"] = "bocha"
    MCP_SEARCH_TRANSPORT: Literal["streamable_http", "stdio"] = "streamable_http"
    MCP_SEARCH_SERVER_URL: str = "https://mcp.bochaai.com/mcp"
    MCP_SEARCH_TOOL_NAME: str = "bocha_web_search"
    MCP_SEARCH_API_KEY: str = ""
    MCP_SEARCH_TIMEOUT_SECONDS: int = 10
    MCP_SEARCH_FALLBACK_SERVER_URL: str = ""
    MCP_SEARCH_FALLBACK_TOOL_NAME: str = ""
    MCP_SEARCH_FALLBACK_API_KEY: str = ""

    # ---------- 限流 ----------
    RATE_LIMIT_C_QA_PER_MIN: int = 20
    RATE_LIMIT_C_WEB_PER_MIN: int = 5

    @model_validator(mode="after")
    def _validate_mineru_settings(self) -> "Settings":
        """按运行环境与 MINERU_MODE 校验 MinerU 必需配置。

        规则：
            1. 生产环境（`APP_ENV=prod`）强制使用 `MINERU_MODE=local`，禁止启用云端模式。
            2. `local` 模式必须配置合法 HTTP/HTTPS `MINERU_LOCAL_BASE_URL`，无需云端 Token。
            3. `cloud` 模式必须配置合法 `MINERU_API_BASE_URL` 与非空 `MINERU_API_TOKEN`。
        """
        # 显式选择本地联调时，即使已配置云端 Token 也不能覆盖用户的选择。
        if self.APP_ENV == "dev" and "MINERU_MODE" not in self.model_fields_set:
            self.MINERU_MODE = "cloud"

        if self.APP_ENV == "prod" and self.MINERU_MODE != "local":
            raise ValueError(
                "生产环境 (APP_ENV=prod) 强制要求 MINERU_MODE=local，禁止使用云端解析"
            )

        if self.MINERU_MODE == "local":
            parsed_local = urlsplit(self.MINERU_LOCAL_BASE_URL.strip())
            if parsed_local.scheme not in {"http", "https"} or not parsed_local.netloc:
                raise ValueError(
                    "MINERU_MODE=local 时必须配置合法的 HTTP/HTTPS MINERU_LOCAL_BASE_URL"
                )
        else:
            parsed_cloud = urlsplit(self.MINERU_API_BASE_URL.strip())
            if parsed_cloud.scheme not in {"http", "https"} or not parsed_cloud.netloc:
                raise ValueError(
                    "MINERU_MODE=cloud 时必须配置合法的 HTTP/HTTPS MINERU_API_BASE_URL"
                )
            if not self.MINERU_API_TOKEN.strip():
                raise ValueError("MINERU_MODE=cloud 时必须配置非空的 MINERU_API_TOKEN")
        return self

    @property
    def expected_milvus_description(self) -> str:
        """构造 Milvus Collection 描述契约字符串。

        应用启动时必须比对现存 Collection 的 description 与该属性是否一致，
        防止切换 Embedding 模型或维度后在未重建索引的情况下混写向量（红线 2）。

        Returns:
            形如 `embed_model=...;version=...;dim=...;sparse=milvus_bm25_zh` 的契约串。
        """
        return (
            f"embed_model={self.EMBED_MODEL};"
            f"version={self.EMBED_VERSION};"
            f"dim={self.EMBED_DIM};"
            f"sparse=milvus_bm25_zh"
        )


@lru_cache
def get_settings() -> Settings:
    """获取进程级缓存的全局配置单例。

    使用 `lru_cache` 避免每次请求重复解析 `.env` 文件与环境变量；
    测试中若需变更环境变量，应先调用 `get_settings.cache_clear()`。

    Returns:
        已初始化的 `Settings` 实例。
    """
    return Settings()
