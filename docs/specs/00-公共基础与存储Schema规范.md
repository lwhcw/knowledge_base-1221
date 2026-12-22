# 00-公共基础与存储 Schema 规范（AI 编码统一契约）

> **地位**：本文件是 M01–M11 所有模块详细设计的公共基础契约。所有后端表名、字段名、Milvus/Neo4j/MongoDB/MinIO/Redis 结构、统一响应格式、错误码、环境变量与文件目录放置，均以本文为唯一标准，模块文档不得冲突。

---

## 1. 工程目录与文件规划总览

```text
knowledge_base-1221/
├── docs/
│   ├── PRD-旅游掌柜智库需求文档.md
│   ├── ARCH-旅游掌柜智库RAG技术架构方案.md
│   ├── 概要设计总纲-旅游掌柜智库.md
│   ├── diagrams/                      # 8 张高清 JPG + src/ HTML 源码
│   └── specs/                         # 本目录：AI 编码唯一依据（00 + M01~M11）
├── backend/                           # Python 3.11 + FastAPI 后端
│   ├── pyproject.toml
│   ├── alembic.ini
│   ├── alembic/versions/              # MySQL 迁移脚本
│   ├── app/
│   │   ├── main.py                    # FastAPI 应用入口与生命周期
│   │   ├── core/
│   │   │   ├── config.py              # Pydantic Settings（环境变量）
│   │   │   ├── security.py            # JWT / bcrypt / access_scope 注入
│   │   │   ├── response.py            # 统一响应体与分页模型
│   │   │   ├── exceptions.py          # 业务异常与全局错误码
│   │   │   ├── rate_limit.py          # Redis 滑动窗口限流中间件
│   │   │   ├── trace.py               # trace_id 中间件与 Loguru 配置
│   │   │   └── deps.py                # FastAPI Depends 公共依赖
│   │   ├── db/
│   │   │   ├── mysql.py               # AsyncEngine & AsyncSession
│   │   │   ├── milvus.py              # pymilvus 客户端与 Collection 初始化
│   │   │   ├── neo4j.py               # AsyncDriver 与约束初始化
│   │   │   ├── mongo.py               # Motor 客户端与索引初始化
│   │   │   ├── minio.py               # MinIO 客户端与 Bucket 初始化
│   │   │   └── redis.py               # async redis + 分布式锁工具
│   │   ├── models/                    # SQLAlchemy 2.0 ORM（对应第 4.1 节）
│   │   ├── schemas/                   # Pydantic v2 请求/响应 DTO
│   │   ├── providers/                 # M09：LLM / Embedding / Reranker / MCP
│   │   ├── graph/                     # M05：LangGraph State / Nodes / Builder
│   │   ├── ingestion/                 # M04：转 MD / 图片抽取 / 分块 / 图谱 / 清理
│   │   ├── services/                  # M01/M02/M03/M06/M07/M08 业务服务层
│   │   ├── tasks/                     # Celery app / ingest_tasks / beat_tasks
│   │   └── api/
│   │       ├── v1/
│   │       │   ├── router.py          # 汇总路由
│   │       │   ├── b_auth.py          # M01 /api/v1/b/auth/*
│   │       │   ├── b_users.py         # M01 /api/v1/b/users/*
│   │       │   ├── b_dict.py          # M02 /api/v1/b/dict/*
│   │       │   ├── b_docs.py          # M03 /api/v1/b/documents/*
│   │       │   ├── b_feedback.py      # M08 /api/v1/b/feedback/*
│   │       │   ├── b_chat.py          # M05/M06 /api/v1/b/chat/*
│   │       │   ├── c_chat.py          # M05/M06 /api/v1/c/chat/*
│   │       │   ├── c_dict.py          # M02 /api/v1/c/dict/*（只读目的地/品类）
│   │       │   ├── c_feedback.py      # M08 /api/v1/c/feedback/*
│   │       │   └── common_images.py   # M07 /api/v1/common/images/*
│   └── tests/                         # pytest 单元与集成测试
├── frontend/                          # pnpm Monorepo（Vue 3 + TypeScript + Vite，无 TailwindCSS）
│   ├── pnpm-workspace.yaml
│   ├── package.json
│   ├── packages/
│   │   └── shared/                    # 共享 TS 类型、SSE 客户端、MarkdownRenderer、图片鉴权工具
│   └── apps/
│       ├── c-web/                     # M10 C 端前台（Vant 4，独立样式与 H5 视口适配，构建至 /c/）
│       └── b-admin/                   # M11 B 端后台（Element Plus + ECharts，构建至 /b/）
└── deploy/
    ├── docker-compose.yml             # MySQL/Milvus(2.5+)/etcd/共享MinIO/Neo4j/MongoDB/Redis/API/Worker/Beat/Nginx（含 mem_limit 与 healthcheck）
    ├── nginx/default.conf             # /c/ 与 /b/ 静态资源、反代、SSE proxy_buffering off
    └── .env.example                   # 全量环境变量模板
```

### 1.1 代码注释与作用说明规范（全栈强制）
为保证代码可读性、便于人工走查与后续维护，所有 AI 生成及人工修改的代码必须满足以下三层注释要求：
1. **文件头模块说明**：每个 `.py` / `.ts` / `.vue` 文件顶部必须包含模块级文档注释，明确说明：
   - 本文件的核心职责与定位；
   - 所属模块编号（如 `Phase 0 公共基础`、`M01 账号与鉴权`）；
   - 主要对外暴露的类、函数或组件。
2. **类与函数级 Docstring（中文）**：所有公共类、ORM 模型、API 路由、Service 方法与工具函数必须编写中文文档注释（Python 用三引号 Docstring，TypeScript 用 JSDoc `/** ... */`），说明：
   - 核心作用；
   - 关键入参含义与约束；
   - 返回值结构；
   - 可能抛出的业务异常（如 `BusinessError(ErrorCode.FORBIDDEN)`）或关键副作用。
3. **关键逻辑行内注释（重“意图”轻“翻译”）**：凡涉及以下逻辑必须在对应代码块上方或行尾写明原因（Why）：
   - 权限隔离与作用域收窄（红线 1）；
   - 版本切换生效点、分布式锁与异步补偿（红线 3 / D1）；
   - 缓存 Key 构造、失效与降级门槛（P0-03 / D5）；
   - 资源释放（如 MinIO 流关闭、连接池销毁）与并发安全处理。

---

## 2. 接口通信与错误码规范

### 2.1 统一 JSON 响应体
所有非流式、非二进制接口返回：
```json
{
  "code": 0,
  "message": "ok",
  "data": {},
  "trace_id": "tr_20261221_8f9a2b1c"
}
```
分页结构（置于 `data` 内）：
```json
{
  "items": [],
  "total": 120,
  "page": 1,
  "page_size": 20
}
```

### 2.2 SSE 流式问答协议（`Content-Type: text/event-stream`）
问答接口按以下固定时序与互斥规则推送事件：
- **成功时序**：`status*` → `meta` → `delta*` → `status(checking)?` → `done`
- **建流前失败**：直接返回 HTTP 4xx/5xx 状态码与第 2.1 节统一 JSON 响应体。
- **建流后失败**：已发送事件 → `error` → 关闭连接；同一条流中 `done` 与 `error` **严格互斥**；客户端主动断开时取消上游生成，不保存半截回答。
- **TTFT 统计口径**：从发起请求到收到首个非空正文 `delta` 计时（`status` 阶段提示不计作首字）。

事件载荷约定：
1. `event: status` → `{"stage": "routing|retrieving|web_searching|generating|checking", "message": "正在检索知识库..."}`（允许在正文 `delta` 后出现 `checking`）
2. `event: meta` → `{"message_id": "msg_xxx", "session_id": "sess_xxx", "intent": "travel_qa", "source_type": "kb|web|hybrid|none", "citations": [...]}`
3. `event: delta` → `{"content": "增量文本片段"}`（多次）
4. `event: done` → `{"message_id": "msg_xxx", "latency_ms": 1820, "self_check_passed": true, "verification_warning": null}`（中低置信回答若尾随自校验不通过，`self_check_passed=false` 且返回 `verification_warning` 柔和提示，不覆写用户正在阅读的正文）
5. `event: error` → `{"code": 50001, "message": "服务繁忙，请稍后重试", "trace_id": "..."}`

### 2.3 鉴权、访客凭证（D2）与图片缓存（D4）约定
| 端侧 | Header / 参数 | 服务端派生上下文 `RequestContext` |
| :--- | :--- | :--- |
| B 端 `/api/v1/b/*` | `Authorization: Bearer <access_token>` | `client_type="b_end"`, `user_id`, `role`, `access_scope=["public","internal"]` |
| C 端 `/api/v1/c/*` | `X-Session-Id: <visitor_uuid>`（**匿名访客凭证 `visitor_id`**，首次缺省时服务端自动签发并通过响应头 `X-Session-Id` 回传） | `client_type="c_end"`, `visitor_id`, `user_id=None`, `access_scope=["public"]` |
| 图片代理 `/api/v1/common/images/{image_key}` | 可选 `Authorization` 或 URL `?token=<short_sig>`（短时签名显式绑定 `purpose`: `online` / `admin_preview`） | 在线访问强校验文档启用/未删/有效期内/当前版本并取最严可见性；B 端管理预览历史/禁用图须持 `purpose=admin_preview` 签名 |

- **D2 访客与会话分离**：`X-Session-Id` 仅标识匿名访客（`visitor_id`），聊天 `session_id` 由服务端独立生成并绑定 `visitor_id`；Body 中的 `session_id` 不得覆盖访客身份，限流统一以 `visitor_id` + IP 为维度。
- **D4 图片缓存头契约**：
  - `public` 图片：`Cache-Control: public, max-age={min(60, 剩余有效秒数)}`（公开转内部后服务端立即按新权限拦截，接受已有客户端缓存最长 60 秒窗口）。
  - `internal` 图片：`Cache-Control: private, no-store`。
  - 鉴权失败（`403`/`40301`）及异常响应：一律 `Cache-Control: no-store`。

> **铁律**：任何接口都**禁止**接受前端传入的 `access_scope` 来放宽权限；B 端模拟 C 端视角时，只允许传入 `visibility_filter="public"` 收窄权限（即 `requested ∩ access_scope`）。

### 2.4 全局错误码表
| 错误码 | HTTP | 含义 |
| :--- | :--- | :--- |
| `0` | 200 | 成功 |
| `40001` | 400 | 参数校验失败 |
| `40002` | 400 | 不支持的文件格式或文件超限（>50MB） |
| `40003` | 400 | 有效期非法（`valid_to < valid_from`） |
| `40004` | 400 | 目的地节点下存在子节点或关联文档，禁止删除 |
| `40101` | 401 | 未登录或 Token 无效/过期 |
| `40102` | 401 | 用户名或密码错误 |
| `40103` | 401 | 账号已被禁用 |
| `40301` | 403 | 无权访问该资源（如 C 端访问 `internal` 图片/文档/会话） |
| `40302` | 403 | 角色权限不足（需 `admin` 角色） |
| `40401` | 404 | 资源不存在（文档/会话/消息/图片/反馈/字典） |
| `40901` | 409 | 唯一键冲突（用户名/同级目的地名重复） |
| `40902` | 409 | 文档正在解析或版本替换中（分布式锁占用），请稍后重试 |
| `42901` | 429 | 请求过于频繁（触发限流） |
| `50001` | 500 | 系统内部错误 |
| `50201` | 502 | 上游模型服务调用失败（LLM / Embedding / Reranker） |
| `50202` | 502 | MCP 联网搜索服务调用失败（业务层应降级，非必要不抛 502） |

---

## 3. 环境变量配置规范（`deploy/.env.example`）

```env
# 应用基础
APP_ENV=dev                          # dev | prod
APP_PORT=8000
JWT_SECRET_KEY=change-me-in-prod
JWT_EXPIRE_MINUTES=1440
IMAGE_SIGN_TTL_SECONDS=300

# 五库 + Redis
MYSQL_DSN=mysql+aiomysql://root:pass@mysql:3306/travel_kb?charset=utf8mb4
MILVUS_URI=http://milvus:19530
MILVUS_COLLECTION=travel_kb_chunks
NEO4J_URI=bolt://neo4j:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=pass
MONGO_URI=mongodb://mongodb:27017
MONGO_DB=travel_kb
MINIO_ENDPOINT=minio:9000
MINIO_ACCESS_KEY=minioadmin
MINIO_SECRET_KEY=minioadmin
MINIO_SECURE=false
REDIS_URL=redis://redis:6379/0

# 模型适配层（开发云端 -> 生产本地仅改此处）
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=sk-xxx
LLM_MODEL=qwen-plus
LLM_LIGHT_MODEL=qwen-turbo
LLM_KG_MODEL=qwen-plus
LLM_TIMEOUT_SECONDS=60

EMBED_PROVIDER=openai_compat         # 统一标准 OpenAI /v1/embeddings（TEI / Xinference / Ollama 均兼容，仅输出 1024 维稠密向量）
EMBED_BASE_URL=http://host.docker.internal:8001/v1
EMBED_API_KEY=local
EMBED_MODEL=BAAI/bge-m3
EMBED_VERSION=v1.0
EMBED_DIM=1024

RERANK_PROVIDER=dashscope            # dashscope | local_compat（vLLM / Xinference / TEI）
RERANK_BASE_URL=https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank
RERANK_API_KEY=sk-xxx
RERANK_MODEL=qwen3.7-text-rerank     # 以百炼控制台实际可用 Model ID 为准
RERANK_THRESHOLD=0.35
RERANK_FALLBACK_DENSE_THRESHOLD=0.60 # D5：Reranker 异常降级时主路稠密余弦命中门槛（禁止写死 0.50）
SELF_CHECK_SKIP_THRESHOLD=0.75       # 高置信度跳过同步自校验阈值

# 文档转换与分块（PDF、DOCX、TXT 统一使用 MinerU：开发默认云端 v4，包含内部测试资料，生产强制独立部署内网 MinerU HTTP 服务）
# MINERU_MODE=cloud                  # 省略时 dev 用 cloud，test 和 prod 用 local。prod 禁止 cloud。
MINERU_LOCAL_BASE_URL=http://mineru:8000 # 独立部署内网 MinerU HTTP 服务地址（支持容器服务名/内网 IP）
MINERU_LOCAL_API_KEY=                # 可选：内网 MinerU 鉴权令牌
MINERU_LOCAL_AUTH_HEADER=Authorization # 可选：鉴权头名（Authorization 默认加 Bearer 前缀，其他头名直传）
MINERU_LOCAL_BACKEND=pipeline        # 可选：本地 mineru-api 推理后端（pipeline / vlm-transformers 等）
MINERU_API_BASE_URL=https://mineru.net/api/v4
MINERU_API_TOKEN=                    # 仅 MINERU_MODE=cloud 必填；local 模式无需配置
MINERU_MODEL_VERSION=vlm             # 云端模型版本：vlm | pipeline
MINERU_IS_OCR=true                   # 兼容扫描件 PDF
MINERU_ENABLE_TABLE=true             # 开启表格识别
MINERU_ENABLE_FORMULA=false          # 旅游文档关闭公式识别，防误转 LaTeX
MINERU_LANGUAGE=ch                   # ch | en | auto
MINERU_POLL_INTERVAL_SECONDS=3
MINERU_TIMEOUT_SECONDS=180
INGEST_CHUNK_SIZE=700                # 单切片目标字符数（500~800）
INGEST_CHUNK_OVERLAP=100             # 相邻切片重叠字符数（80~120）
INGEST_MAX_TABLE_CHARS=3000          # 单表格切片上限（超出按行拆分并重复表头）

# MCP 联网搜索（可插拔，V1 开发期默认锁定博查 Bocha）
MCP_SEARCH_ENABLED=true
MCP_SEARCH_PROVIDER=bocha            # bocha | zhipu | tavily | custom
MCP_SEARCH_TRANSPORT=streamable_http # streamable_http | stdio
MCP_SEARCH_SERVER_URL=https://mcp.bochaai.com/mcp
MCP_SEARCH_TOOL_NAME=bocha_web_search
MCP_SEARCH_API_KEY=
MCP_SEARCH_TIMEOUT_SECONDS=10

# 限流
RATE_LIMIT_C_QA_PER_MIN=20
RATE_LIMIT_C_WEB_PER_MIN=5
```

---

## 4. 五库详细 Schema 规范

### 4.1 MySQL 8.0 DDL（字符集 `utf8mb4_0900_ai_ci`）

```sql
CREATE TABLE sys_user (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    username VARCHAR(64) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    display_name VARCHAR(64) NOT NULL,
    role ENUM('admin', 'editor', 'staff') NOT NULL DEFAULT 'staff',
    status TINYINT NOT NULL DEFAULT 1 COMMENT '1启用 0禁用',
    last_login_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

CREATE TABLE dict_destination (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    parent_id BIGINT NULL COMMENT '顶级为NULL',
    parent_id_norm BIGINT AS (IFNULL(parent_id, 0)) STORED COMMENT '并发唯一性归一化列（规避NULL不判重）',
    name VARCHAR(64) NOT NULL,
    level ENUM('province', 'city', 'scenic') NOT NULL,
    path VARCHAR(255) NOT NULL COMMENT '规范路径如 /云南/大理/大理古城',
    aliases JSON NULL COMMENT '别名数组，供实体归一化',
    sort_order INT NOT NULL DEFAULT 0,
    is_enabled TINYINT NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_parent_norm_name (parent_id_norm, name),
    KEY idx_path (path)
);

CREATE TABLE dict_category_tag (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    category ENUM('traffic', 'scenic', 'route', 'food', 'hotel') NOT NULL,
    tag_name VARCHAR(64) NOT NULL,
    sort_order INT NOT NULL DEFAULT 0,
    is_enabled TINYINT NOT NULL DEFAULT 1,
    UNIQUE KEY uk_cat_tag (category, tag_name)
);

CREATE TABLE kb_document (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    title VARCHAR(200) NOT NULL,
    destination_id BIGINT NOT NULL,
    destination_path VARCHAR(255) NOT NULL,
    category ENUM('traffic', 'scenic', 'route', 'food', 'hotel') NOT NULL,
    tags JSON NULL COMMENT '子标签数组',
    visibility ENUM('public', 'internal') NOT NULL DEFAULT 'public',
    valid_from DATE NOT NULL,
    valid_to DATE NULL COMMENT 'NULL表示长期有效',
    current_version INT NOT NULL DEFAULT 1,
    minio_object_key VARCHAR(512) NOT NULL COMMENT '当前生效原文件Key',
    md_object_key VARCHAR(512) NULL COMMENT '当前生效标准MD Key',
    file_ext VARCHAR(16) NOT NULL COMMENT 'docx/pdf/md/txt',
    file_size BIGINT NOT NULL DEFAULT 0,
    parse_status ENUM('pending', 'processing', 'ready', 'failed') NOT NULL DEFAULT 'pending',
    error_msg TEXT NULL,
    is_enabled TINYINT NOT NULL DEFAULT 1,
    remark VARCHAR(500) NULL,
    created_by BIGINT NOT NULL,
    updated_by BIGINT NOT NULL,
    is_deleted TINYINT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_filter (is_deleted, is_enabled, visibility, category, destination_path),
    KEY idx_valid_to (valid_to),
    KEY idx_parse_status (parse_status)
);

CREATE TABLE kb_document_version (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    doc_id BIGINT NOT NULL,
    version INT NOT NULL,
    file_name VARCHAR(255) NOT NULL,
    file_hash CHAR(64) NOT NULL COMMENT 'SHA-256',
    minio_object_key VARCHAR(512) NOT NULL,
    md_object_key VARCHAR(512) NULL,
    chunk_count INT NOT NULL DEFAULT 0,
    entity_count INT NOT NULL DEFAULT 0,
    image_count INT NOT NULL DEFAULT 0,
    status ENUM('pending', 'processing', 'active', 'archived', 'failed') NOT NULL DEFAULT 'pending',
    error_msg TEXT NULL,
    created_by BIGINT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_doc_ver (doc_id, version),
    KEY idx_doc_status (doc_id, status)
);

CREATE TABLE kb_document_image (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    doc_id BIGINT NOT NULL,
    version INT NOT NULL,
    image_key VARCHAR(64) NOT NULL UNIQUE COMMENT '如 img_20261221_a1b2c3d4',
    minio_object_key VARCHAR(512) NOT NULL,
    mime_type VARCHAR(64) NOT NULL,
    visibility ENUM('public', 'internal') NOT NULL,
    caption_hint VARCHAR(255) NULL,
    is_deleted TINYINT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_doc_ver (doc_id, version)
);

CREATE TABLE qa_feedback (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    session_id VARCHAR(64) NOT NULL,
    message_id VARCHAR(64) NOT NULL,
    client_type ENUM('c_end', 'b_end') NOT NULL,
    user_id BIGINT NULL,
    rating ENUM('up', 'down') NOT NULL,
    reason_tags JSON NULL COMMENT '["outdated","irrelevant","missing_info","wrong_citation","other"]',
    comment VARCHAR(1000) NULL,
    status ENUM('pending', 'resolved', 'ignored') NOT NULL DEFAULT 'pending',
    related_doc_ids JSON NULL,
    source_type VARCHAR(16) NULL COMMENT 'kb/web/hybrid/none',
    handler_id BIGINT NULL,
    handle_note VARCHAR(500) NULL,
    handled_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uk_msg_client (message_id, client_type),
    KEY idx_status_rating (status, rating, created_at)
);

CREATE TABLE sys_audit_log (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    user_id BIGINT NULL,
    action VARCHAR(64) NOT NULL COMMENT 'doc_upload/doc_replace/doc_delete/feedback_handle等',
    target_type VARCHAR(32) NOT NULL,
    target_id VARCHAR(64) NOT NULL,
    detail JSON NULL,
    ip VARCHAR(64) NULL,
    trace_id VARCHAR(64) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_action_time (action, created_at)
);
```

### 4.2 Milvus 2.5+ Collection Schema（`travel_kb_chunks`）
| 字段名 | 类型 | 参数/索引 | 说明 |
| :--- | :--- | :--- | :--- |
| `chunk_id` | `VARCHAR` | `max_length=64`, `is_primary=True` | `{doc_id}_v{version}_{seq}` |
| `dense_vector` | `FLOAT_VECTOR` | `dim=1024`, `HNSW (COSINE, M=16, efConstruction=200)` | BGE-M3 稠密向量（标准 OpenAI `/v1/embeddings`） |
| `sparse_vector` | `SPARSE_FLOAT_VECTOR` | `SPARSE_INVERTED_INDEX (BM25)` | **Milvus 2.5+ 原生 BM25 Function 自动生成**（写入时无需外部传入） |
| `doc_id` | `INT64` | `INVERTED` | MySQL `kb_document.id` |
| `version` | `INT32` | `INVERTED` | 文档版本号 |
| `visibility` | `VARCHAR` | `max_length=16`, `INVERTED` | `public` / `internal` |
| `category` | `VARCHAR` | `max_length=16`, `INVERTED` | 五大品类枚举 |
| `destination_path` | `VARCHAR` | `max_length=256`, `INVERTED` | 如 `/云南/大理/大理古城` |
| `valid_from_ts` | `INT64` | `STL_SORT` | 生效日 00:00:00 Unix 秒 |
| `valid_to_ts` | `INT64` | `STL_SORT` | 失效日 23:59:59 Unix 秒（长期为 `9999999999`） |
| `is_enabled` | `BOOL` | `INVERTED` | 是否生效（仅当前版本且未禁用为 `True`） |
| `doc_title` | `VARCHAR` | `max_length=256` | 文档标题快照 |
| `section_title` | `VARCHAR` | `max_length=512` | Markdown 标题面包屑 |
| `content` | `VARCHAR` | `max_length=8192`, `enable_analyzer=True`, `analyzer_params={"type": "chinese"}` | 切片正文（含 `{{IMG:img_xxx}}`）；**必须显式开启中文分词器**供 BM25 Function 使用 |
| `image_keys` | `JSON` | — | `["img_xxx", ...]` |

> **BM25 Function 绑定**：建表时添加 `Function(name="content_bm25", function_type=FunctionType.BM25, input_field_names=["content"], output_field_names=["sparse_vector"])`。
> **Collection 元数据校验**：在 Collection `description` 写入 `embed_model=BAAI/bge-m3;version=v1.0;dim=1024;sparse=milvus_bm25_zh`，后端启动时校验与 `.env` 一致，不一致则拒绝启动并告警。

### 4.3 Neo4j 5.x 约束与隔离规范
- **节点标签**：`:Destination`（与景区或特产有关的具名地名）、`:ScenicSpot`（具名景区或景点）、`:Food`（具名特产或地方食物）。统一附加 `:TravelEntity`，并以 `label` 属性记录业务标签。
- **唯一约束与索引**：
  ```cypher
  CREATE CONSTRAINT entity_uid IF NOT EXISTS FOR (e:TravelEntity) REQUIRE e.uid IS UNIQUE;
  CREATE INDEX entity_name_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.name);
  CREATE INDEX entity_dest_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.destination_path);
  ```
  - `uid` 规范：`{label_lower}:{normalized_name}:{destination_city}`（实体归一化后生成）。
- **关系类型与端点**：`LOCATED_IN`、`NEAR_BY` 的两端均为地点（`Destination` 或 `ScenicSpot`）；`RECOMMENDS` 从地点指向 `Food`，表达资料明确说明的地方特产或推荐美食。线路、交通方式、酒店和商户不作为图谱实体。
- **关系必填属性**：`doc_id` (int)、`version` (int)、`visibility` (`public`/`internal`)、`category` (string)、`destination_path` (string)、`valid_from_ts` (int)、`valid_to_ts` (int)、`is_enabled` (bool)、`desc` (string)、`doc_title` (string)。
- **查询强制过滤模板（逐跳检查每条边）**：
  ```cypher
  WHERE ALL(n IN nodes(p) WHERE n.label IN ['Destination', 'ScenicSpot', 'Food'])
  AND ALL(r IN relationships(p) WHERE
    r.visibility IN $access_scope
    AND r.is_enabled = true
    AND r.valid_from_ts <= $now_ts
    AND r.valid_to_ts >= $now_ts
    AND ($category IS NULL OR r.category = $category)
    AND ($dest_prefix IS NULL OR r.destination_path = $dest_prefix OR r.destination_path STARTS WITH ($dest_prefix + '/'))
    AND startNode(r).label IN ['Destination', 'ScenicSpot']
    AND ((type(r) IN ['LOCATED_IN', 'NEAR_BY'] AND endNode(r).label IN ['Destination', 'ScenicSpot'])
      OR (type(r) = 'RECOMMENDS' AND endNode(r).label = 'Food'))
  )
  ```

### 4.4 MongoDB 7.x 集合与索引
- **`chat_sessions`**：
  ```json
  {
    "session_id": "sess_uuid",
    "client_type": "c_end",
    "visitor_id": "vis_uuid_from_x_session_id",
    "user_id": null,
    "title": "大理古城美食推荐",
    "default_destination_path": "/云南/大理",
    "default_category": null,
    "message_count": 4,
    "cleared_at": null,
    "is_deleted": false,
    "created_at": "ISODate",
    "updated_at": "ISODate"
  }
  ```
  索引：`{session_id: 1}` (unique)、`{client_type: 1, visitor_id: 1, updated_at: -1}`、`{client_type: 1, user_id: 1, updated_at: -1}`。
- **`chat_messages`**：
  ```json
  {
    "message_id": "msg_uuid",
    "session_id": "sess_uuid",
    "client_type": "c_end",
    "visitor_id": "vis_uuid_from_x_session_id",
    "role": "assistant",
    "content": "大理古城推荐...",
    "effective_scope": ["public"],
    "intent": "travel_qa",
    "rewritten_query": "大理古城附近推荐美食",
    "web_search_enabled": true,
    "source_type": "kb",
    "source_doc_refs": [{"doc_id": 12, "version": 2}],
    "citations": [
      {
        "index": 1,
        "source": "kb",
        "doc_id": 12,
        "version": 2,
        "doc_title": "大理美食指南",
        "visibility": "public",
        "category": "food",
        "destination_path": "/云南/大理/大理古城",
        "section_title": "大理古城 > 特色美食",
        "snippet": "...",
        "image_keys": ["img_20261221_a1b2c3d4"],
        "score": 0.86
      }
    ],
    "graph_context": [{"text": "大理古城 -[NEAR_BY]-> 人民路小吃街（步行5分钟）", "doc_id": 12, "version": 2}],
    "self_check_passed": true,
    "verification_warning": null,
    "latency_ms": 1650,
    "trace_id": "tr_xxx",
    "created_at": "ISODate"
  }
  ```
  索引：`{message_id: 1}` (unique)、`{session_id: 1, created_at: 1}`、`{source_type: 1, created_at: -1}`。

### 4.5 MinIO Bucket 与共用部署规范
- **强制单实例共用**：`deploy/docker-compose.yml` 中业务对象存储与 Milvus Standalone **共用同一个 MinIO 容器**，通过 Bucket 物理隔离：
  - `milvus-bucket`（Milvus 内部对象存储）
  - `kb-raw-docs`（Private）：`{doc_id}/v{version}/{safe_filename}`
  - `kb-parsed-md`（Private）：`{doc_id}/v{version}/content.md`
  - `kb-images`（Private）：`{doc_id}/v{version}/{image_key}.{ext}`
- **本地开发内存预算与健康检查**：各存储容器必须配置 `mem_limit` 与 `healthcheck`（`depends_on: condition: service_healthy`），建议开发机上限：MySQL `1G`、Milvus `2G`、etcd `512M`、MinIO `512M`、Neo4j `1.5G`（JVM Heap `512m`）、MongoDB `1G`、Redis `256M`（合计 ≤ 7GB）。

### 4.6 Celery 双队列与 Redis Key 命名规范

知识库维护扩展沿用原有五库结构。Redis 的 `tk:maintenance:job:{job_id}` 保存任务进度与报告，`tk:maintenance:latest:{operation}` 指向最近一次任务，均保留 7 天，不缓存正文、引用或密钥。巡检、批量清理走 maintenance_queue，重新向量化走 ingest_queue。重建复用文档锁和问答 epoch，不切换 MySQL 版本。
- **Celery 队列隔离**：
  - `ingest_queue`：耗时任务（`ingest_document_task`），独立并发数控制，避免大 PDF 阻塞轻量任务。
  - `maintenance_queue`：轻量维护与定时任务（`cleanup_old_version_task`、`delete_document_assets_task`、`sync_metadata_task`、Celery Beat 过期巡检与僵死任务回收）。
| Key 模式 | 用途 | TTL |
| :--- | :--- | :--- |
| `tk:lock:doc:{doc_id}` | 文档入库/替换/删除分布式锁 | 600s（支持看门狗续期） |
| `tk:rl:c:qa:{ip}:{visitor_id}` | C 端问答限流滑动窗口（按 IP + 访客凭证） | 60s |
| `tk:rl:c:web:{ip}:{visitor_id}` | C 端联网搜索限流 | 60s |
| `tk:cache:qa:epoch` | 知识库问答缓存全局逻辑版本号（文档变更/替换提交后 `INCR`） | 持久 |
| `tk:cache:qa:{epoch}:{client_type}:{scope}:{dest}:{cat}:{sha256}` | 热点单轮知识库问答缓存（TTL 取 `min(300s, 最早来源剩余有效秒数)`） | ≤300s |
| `tk:jwt:blacklist:{jti}` | B 端登出 JWT 黑名单 | 剩余有效期 |
| `tk:celery:*` | Celery Broker / Result | 按 Celery 默认 |
