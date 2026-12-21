from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局应用配置，严格从环境变量 / .env 加载，禁止硬编码。"""

    model_config = SettingsConfigDict(
        env_file=(".env", "../deploy/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------- 应用基础 ----------
    APP_ENV: Literal["dev", "prod", "test"] = "dev"
    APP_PORT: int = 8000
    LOG_LEVEL: str = "INFO"
    JWT_SECRET_KEY: str = "change-me-to-a-strong-32-char-secret"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440
    IMAGE_SIGN_TTL_SECONDS: int = 300
    INIT_ADMIN_USERNAME: str = "admin"
    INIT_ADMIN_PASSWORD: str = "ChangeMe123!"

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

    # ---------- 模型适配层 ----------
    LLM_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "qwen-plus"
    LLM_LIGHT_MODEL: str = "qwen-turbo"
    LLM_KG_MODEL: str = "qwen-plus"
    LLM_TIMEOUT_SECONDS: int = 60

    EMBED_PROVIDER: Literal["openai_compat"] = "openai_compat"
    EMBED_BASE_URL: str = "http://localhost:8001/v1"
    EMBED_API_KEY: str = "local"
    EMBED_MODEL: str = "BAAI/bge-m3"
    EMBED_VERSION: str = "v1.0"
    EMBED_DIM: int = 1024

    RERANK_PROVIDER: Literal["dashscope", "local_compat"] = "dashscope"
    RERANK_BASE_URL: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    RERANK_API_KEY: str = ""
    RERANK_MODEL: str = "qwen3.7-text-rerank"
    RERANK_THRESHOLD: float = 0.35
    RERANK_FALLBACK_DENSE_THRESHOLD: float = 0.60
    SELF_CHECK_SKIP_THRESHOLD: float = 0.75

    # ---------- 文档转换与分块 ----------
    PDF_PARSER: Literal["pymupdf4llm", "docling", "mineru"] = "pymupdf4llm"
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

    # ---------- 限流 ----------
    RATE_LIMIT_C_QA_PER_MIN: int = 20
    RATE_LIMIT_C_WEB_PER_MIN: int = 5

    @property
    def expected_milvus_description(self) -> str:
        """Milvus Collection description 契约，启动时强制校验一致。"""
        return (
            f"embed_model={self.EMBED_MODEL};"
            f"version={self.EMBED_VERSION};"
            f"dim={self.EMBED_DIM};"
            f"sparse=milvus_bm25_zh"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
