# 旅游掌柜智库（RAG）技术架构方案

## 1. 架构设计目标与原则

本方案面向“旅游掌柜智库”V1 需求，采用**自研轻量全栈架构（Python FastAPI + Vue 3/React 前后端分离）**与**五库协同存储矩阵（Milvus + Neo4j + MinIO + MongoDB + MySQL）**，重点解决以下五大核心工程问题：

1. **双路混合检索（Vector + GraphRAG）**：利用 Milvus 稠密/稀疏混合检索解决语义与关键词匹配，结合 Neo4j 旅游知识图谱解决跨品类多跳关联（如“景点 ↔ 周边美食 ↔ 交通方式 ↔ 酒店”）。
2. **全链路 B/C 权限与时效强隔离**：`visibility`（`public`/`internal`）与有效期（`valid_from`/`valid_to`）贯穿 MySQL、Milvus 标量过滤、Neo4j Cypher 查询与 MinIO 图片鉴权代理，杜绝越权泄露。
3. **意图路由与 MCP 联网搜索可控集成**：前置意图分流支持自然闲聊；前台「联网搜索开关」**默认开启**以提升体验，按「知识库优先 + 兜底/强实时自动触发」策略经标准 MCP Client 调用外部搜索工具；用户手动关闭开关时切换为纯本地知识库防幻觉模式。
4. **开发云端 → 生产本地无缝迁移**：通过统一模型适配层（LLM / Reranker / Embedding）解耦模型供应商，且开发与生产复用同一本地 Embedding 模型，避免上线全量重索引。
5. **面向未来高并发的水平扩展能力**：API 服务无状态化、文档解析与图谱构建异步队列化、存储层独立部署，轻松从 5–20 并发平滑扩展至更高并发。

---

## 2. 系统总体架构

![系统总体架构](./diagrams/arch-01-system-architecture.jpg)

---

## 3. 技术栈选型建议

| 层级 | 推荐选型 | 说明 |
| :--- | :--- | :--- |
| **后端框架** | Python 3.11+ / FastAPI / Pydantic v2 / SQLAlchemy 2.0 | 异步高并发，原生支持 SSE 流式输出，AI 生态契合度最高 |
| **前端框架** | Vue 3 + TypeScript + Vite（B 端 Element Plus + ECharts；C 端 Vant 4），采用 pnpm Monorepo 隔离样式 | 彻底避免 B/C 端全局 CSS 与 rem/px 适配互相干扰，共享 `packages/shared` 公共组件与类型 |
| **异步任务队列** | **Celery 5 + Redis + Celery Beat**（拆分 `ingest_queue` 与 `maintenance_queue`） | 解耦耗时的文档解析/图谱抽取与轻量维护任务；Redis 同时承载 C 端限流与热点缓存 |
| **向量数据库** | **Milvus 2.5+**（开启原生 BM25 + `chinese` 分词器） | BGE-M3 仅输出 1024 维稠密向量走标准 OpenAI `/v1/embeddings`，稀疏向量由 Milvus 2.5 原生 BM25 自动计算 |
| **知识图谱** | **Neo4j 5.x** | 成熟 Cypher 查询，天然适配旅游实体多跳关系检索 |
| **对象存储** | **MinIO** | 存储原始上传文件与解析提取的内嵌图片 |
| **文档数据库** | **MongoDB 7.x** | 存储结构灵活的多轮会话记忆、消息流与引用快照 |
| **关系数据库** | **MySQL 8.0** | 存储用户、权限、文档元数据、版本记录、目的地字典与反馈处理台账 |
| **文档统一转 MD** | V1 默认 `MarkItDown`（docx/txt）+ `python-docx`（图片抽取）+ `PyMuPDF4LLM`（pdf）；预留 `Docling`/`MinerU` 可选扩展接口 | V1 镜像轻量易部署，保留标题层级、表格与内嵌图片位置 |
| **MCP 集成** | 官方 Python `mcp` SDK（Streamable HTTP / Stdio Client），开发期默认锁定 **博查 Bocha MCP** | 标准化对接任意 MCP 联网搜索 Server，保持可插拔 |

---

## 4. 五库协同数据模型设计

### 4.1 MySQL（业务元数据与治理）
核心表结构规划：
- `sys_user`：B 端掌柜账号（`id`, `username`, `password_hash`, `role`, `status`, `created_at`）。
- `dict_destination`：目的地层级字典（`id`, `parent_id`, `name`, `level`[省/市/景区], `path` 如 `/云南/大理/大理古城`）。
- `kb_document`：知识文档主表
  - 核心字段：`id`, `title`, `destination_id`, `destination_path`, `category`（`traffic`/`scenic`/`route`/`food`/`hotel`）, `visibility`（`public`/`internal`）, `valid_from`, `valid_to`, `current_version`, `minio_object_key`, `parse_status`（`pending`/`processing`/`ready`/`failed`）, `is_enabled`, `error_msg`, `created_by`, `updated_at`。
- `kb_document_version`：文档版本历史表（`id`, `doc_id`, `version`, `minio_object_key`, `md_object_key`, `file_hash`, `chunk_count`, `entity_count`, `status`[`active`/`archived`], `created_at`）。
- `kb_document_image`：内嵌图片映射表（`id`, `doc_id`, `version`, `image_key`, `minio_object_key`, `visibility`, `caption_hint`, `created_at`），用于图片鉴权代理校验权限。
- `qa_feedback`：自反馈台账表（`id`, `session_id`, `message_id`, `client_type`[`c_end`/`b_end`], `rating`[`up`/`down`], `reason_tags`, `comment`, `status`[`pending`/`resolved`/`ignored`], `related_doc_ids`, `handler_id`, `handle_note`, `created_at`, `updated_at`）。

### 4.2 Milvus（切片向量与元数据过滤）
设计统一 Collection：`travel_kb_chunks`
- **向量字段**：
  - `dense_vector` (`FLOAT_VECTOR`, dim=1024，由本地 BGE-M3 经标准 OpenAI `/v1/embeddings` 生成)
  - `sparse_vector` (`SPARSE_FLOAT_VECTOR`，由 **Milvus 2.5+ 原生 BM25 Function** 基于开启 `analyzer_params={"type": "chinese"}` 的 `content` 字段自动生成，入库无需外部稀疏编码)
- **标量字段（均建标量索引或倒排索引）**：
  - `chunk_id` (`VARCHAR`, Primary Key)
  - `doc_id` (`INT64`)、`version` (`INT32`)
  - `visibility` (`VARCHAR`: `public` | `internal`)
  - `category` (`VARCHAR`: `traffic` | `scenic` | `route` | `food` | `hotel`)
  - `destination_path` (`VARCHAR`, 如 `/云南/大理/大理古城`)
  - `valid_from_ts` (`INT64`, Unix 时间戳)
  - `valid_to_ts` (`INT64`, Unix 时间戳，长期有效设为 `9999999999`)
  - `is_enabled` (`BOOL`)
  - `content` (`VARCHAR`, 切片正文，含图片占位符如 `{{IMG:img_xxx}}`)
  - `image_keys` (`JSON`, 该切片关联的图片 `image_key` 列表)
  - `section_title` (`VARCHAR`, 所属章节标题，用于精准溯源展示)

> **检索强制过滤表达式（C 端示例）**：
> `visibility == "public" and is_enabled == true and valid_from_ts <= {now_ts} and valid_to_ts >= {now_ts}`

### 4.3 Neo4j（轻量旅游知识图谱）
- **核心节点标签（Node Labels）**：
  - `:Destination`（目的地）、`:ScenicSpot`（景点）、`:Hotel`（酒店）、`:Food`（美食/餐厅）、`:Transport`（交通枢纽/线路）、`:Route`（旅游线路）
- **核心关系类型（Relationships）**：
  - `LOCATED_IN`（位于）、`NEAR_BY`（周边/相邻）、`CONNECTS_TO`（交通可达）、`INCLUDES`（线路包含景点/酒店/美食）、`RECOMMENDS`（推荐搭配）
- **权限隔离与版本级联关键设计**：
  - 为防止不同文档共用同一实体（如“大理古城”既出现在公开攻略，也出现在内部报价单）导致**权限泄露或删文档误删实体**，所有**关系（Relationship）**以及实体上的**来源属性**均绑定来源文档信息：
    - 每条关系携带属性：`doc_id`, `version`, `visibility`（`public`/`internal`）, `valid_from_ts`, `valid_to_ts`, `is_enabled`, `desc`（关系描述，如“步行约10分钟可达”）。
    - 每个实体节点维护 `public_doc_ids` 与 `internal_doc_ids` 列表属性（或通过 `(:Entity)-[:MENTIONED_IN]->(:Document {doc_id, visibility, valid_from_ts, valid_to_ts, is_enabled})` 关联）。
  - **C 端 Cypher 查询强制约束**：仅遍历满足 `r.visibility = 'public' AND r.is_enabled = true AND r.valid_from_ts <= $now AND r.valid_to_ts >= $now` 的边与对应公开节点。
  - **版本替换/删除级联**：精准 `MATCH ()-[r {doc_id: $doc_id, version: $old_ver}]-() DELETE r`，并清理不再被任何有效文档引用的孤立节点。

### 4.4 MongoDB（多轮会话记忆与引用快照）
- `chat_sessions`：`session_id`, `client_type`（`c_end`/`b_end`）, `user_id`（B 端有值，C 端为空）, `title`, `created_at`, `updated_at`。
- `chat_messages`：`message_id`, `session_id`, `role`（`user`/`assistant`）, `content`, `intent`（`chitchat`/`travel_qa`/`realtime`）, `web_search_enabled`, `source_type`（`kb`/`web`/`hybrid`/`none`）, `citations`（数组：记录命中文档 ID、标题、切片摘要、图片 keys 或联网 URL/标题）, `graph_context`（命中的图谱三元组摘要）, `latency_ms`, `created_at`。
  - **多轮记忆策略**：取最近 $N$ 轮（如 6 轮）对话窗口，用于**指代消解与查询改写**，同时保持 Prompt 长度可控。

### 4.5 MinIO（原文件与内嵌图片存储）
- Bucket 规划：
  - `kb-raw-docs`：路径 `{doc_id}/v{version}/{filename}`，存放原始上传文档。
  - `kb-parsed-md`：路径 `{doc_id}/v{version}/content.md`，存放统一转换后的标准 Markdown 文档（供后台预览、复查与重新分块复用）。
  - `kb-images`：路径 `{doc_id}/v{version}/{image_key}.{ext}`，存放解析提取的内嵌图片。
- **图片权限防越权**：
  - MinIO Bucket 设置为**私有（Private）**，不对外直接暴露公共读 URL。
  - 前端渲染图片统一请求后端代理接口 `GET /api/v1/images/{image_key}`（或换取短时预签名 URL）：后端查询 MySQL `kb_document_image`，若图片归属 `internal` 文档且请求无合法 B 端 JWT，直接返回 `403 Forbidden`。

---

## 5. 核心流水线设计

### 5.1 文档统一转 Markdown、图片提取与图谱构建流水线
1. **统一转换为标准 Markdown（Canonical Markdown）与图片抽取**：
   - 所有上传的 `.docx` / `.pdf` / `.txt` / `.md` 均通过统一文档转换层归一化为**标准 Markdown**（并归档至 MinIO `kb-parsed-md`，后续调整分块策略时可直接复用标准 MD，无需重复解析原文件）：
     - `.docx`：使用 `MarkItDown` 转换为标准 Markdown，配合 `python-docx` / `mammoth` 图片回调直接提取内嵌图片流上传 MinIO（避免生成巨大 base64 字符串），在对应位置写入统一图片标记 `![caption]({{IMG:img_uuid}})`。
     - `.pdf`：V1 默认采用轻量级 `PyMuPDF4LLM` 按阅读顺序转标准 Markdown，还原标题层级与表格并提取内嵌图片；通过 `DocumentConverter` 抽象接口预留 `Docling` / `MinerU` 作为可选高级 PDF 引擎（不打包入 V1 基础镜像）。
     - `.md` / `.txt`：`.txt` 规范化段落与标题层级后转为 `.md`；`.md` 保留原有结构，并将其中引用的本地/外链图片转存至 MinIO 替换为统一 `{{IMG:img_uuid}}` 标记。
2. **基于 Markdown 的结构感知分块（Chunking）**：
   - 统一使用 `MarkdownHeaderTextSplitter` 思路，优先按 `# / ## / ###` 标题树切分并记录完整面包屑路径写入 `section_title`（如 `大理古城 > 特色美食 > 推荐餐厅`）；超长章节辅以递归字符分块（推荐 500–800 字符，重叠 80–120 字符），**严格保持 Markdown 表格与代码块完整不截断**。
   - 正则解析每个 chunk 中的 `{{IMG:...}}` 占位符，将关联的 `image_key` 列表写入 Milvus `image_keys` 元数据。
3. **双路索引写入**：
   - **向量路**：调用本地 Embedding 模型批量编码，写入 Milvus `travel_kb_chunks`。
   - **图谱路**：异步调用 LLM（结构化 JSON Schema 输出）从分块中抽取旅游实体与关系，经实体归一化（去重、对齐目的地字典）后写入 Neo4j，绑定 `doc_id`、`version`、`visibility`、`valid_from_ts`、`valid_to_ts`。
4. **版本替换的最终一致性**：
   - 采用**“先写新版本 → 切换 MySQL `current_version` 与生效标记 → 异步清理旧版本”**策略，避免更新期间出现检索真空；若新版本解析失败，旧版本保持不受影响。

### 5.2 智能问答、混合检索与 MCP 联网流水线

![智能问答、混合检索与 MCP 联网流水线](./diagrams/arch-02-qa-sequence.jpg)

#### 防幻觉与引用溯源约束
- **置信度门控**：Reranker 最高得分低于设定阈值（如 `0.35`，可按实测微调）时，直接判定为“本地知识库未命中”，绝不强行把不相关切片塞给 LLM 编造答案。
- **结构化引用协议**：Prompt 强制要求 LLM 在事实陈述句末标注 `[1]`、`[2]`，仅允许使用传入上下文中的事实与图片占位符；前端解析 `[n]` 映射为可点击的溯源角标，并将 `{{IMG:img_xxx}}` 替换为鉴权图片组件。

---

## 6. 模型抽象层与「开发云端 → 生产本地」零代码迁移方案

为满足**开发阶段使用云端 LLM/Reranker + 本地 Embedding，上线后全部切换至服务器本地模型**的需求，系统内置统一的 `ModelProvider` 抽象层，所有模型切换均通过 `.env` / 配置中心完成，**业务代码零改动**：

| 模型组件 | 统一接口协议 | 开发阶段配置 | 生产本地部署推荐 | 迁移注意点 |
| :--- | :--- | :--- | :--- | :--- |
| **LLM（对话/路由/图谱抽取）** | OpenAI Compatible HTTP API (`/v1/chat/completions`) | 通义千问 Qwen / DeepSeek 等云端 API | **vLLM** 或 **SGLang** 部署开源模型（如 Qwen2.5-14B/32B-Instruct） | 只需替换 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL_NAME` |
| **Reranker（精排）** | 统一 `BaseReranker` 接口（拆分为 `DashScopeRerankProvider` 与 `LocalCompatRerankProvider`） | 阿里云百炼 API（模型 ID 由 `.env` 配置，以控制台实际可用 Model ID 为准，如 `qwen3.7-text-rerank`） | 下载本地权重经 **vLLM** / **Xinference** / **TEI** 部署（未开放权重时用开源 Qwen3-Reranker-4B/8B 替代） | 替换 `RERANK_PROVIDER` 与 `RERANK_BASE_URL`；上线后微调置信度阈值 |
| **Embedding（向量化）** | 标准 OpenAI `/v1/embeddings`（仅输出 1024 维稠密向量；稀疏向量由 Milvus 2.5 原生 BM25 自动生成） | **本地 Embedding 模型**（`BAAI/bge-m3`，TEI/Xinference/Ollama 均可直接托管） | **复用同一本地 Embedding 模型**（独立部署为 TEI / Xinference 服务以支持并发） | **开发与生产保持同模型同版本，上线免全量重索引！** |

> **工程建议**：将开发期本地 Embedding 通过轻量服务（如 `sentence-transformers` FastAPI 微服务或 Ollama/Xinference）以 HTTP 暴露，既不阻塞主进程，又与生产环境调用方式 100% 一致。

---

## 7. 安全、可观测性与水平扩展设计

### 7.1 安全与防滥用
- **C 端限流**：基于 Redis 对 C 端匿名接口实施滑动窗口限流（例如单 IP 每分钟 20 次问答、开启 MCP 联网搜索每分钟 5 次），防止外部搜索额度与大模型算力被刷。
- **输入安全**：限制单次输入字数（如 500 字），前置 Prompt Injection 防护指令，禁止用户通过提示词套取系统提示词或越权读取内部资料。
- **元数据强校验**：权限过滤条件由后端从 JWT/请求端侧类型**服务端强制注入**，绝不信任前端传入的 `visibility` 参数。

### 7.2 面向未来高并发的扩展路径
- **当前规模（5–20 并发）**：单台应用服务器 Docker Compose 部署（FastAPI + Worker + 前端 Nginx）+ 独立或同机容器化五库即可稳定运行。
- **高并发演进（100+ 并发）**：
  1. FastAPI 保持完全无状态，前置 Nginx/SLB 横向扩展多副本。
  2. 文档入库与图谱抽取 Worker 独立扩容，避免影响在线问答延迟。
  3. Milvus 由 Standalone 平滑升级为 Cluster 分布式部署；MongoDB/MySQL 开启读写分离；热点常见问答（如“景区门票多少钱”）在 Redis 增加语义/精确缓存层。
  4. 本地 LLM 推理层采用 vLLM 配合 Continuous Batching 与多卡张量并行（TP）提升吞吐。

---

## 8. 推荐项目目录结构（与 `docs/specs/00` 与 `AGENTS.md` 严格一致）

```text
knowledge_base-1221/
├── AGENTS.md                      # AI 编程与验收红线规则
├── docs/                          # 需求、架构、图示与 specs/ 详细设计（唯一编码依据）
├── backend/                       # Python FastAPI 后端
│   ├── alembic/                   # MySQL 迁移脚本
│   ├── app/
│   │   ├── api/v1/                # C 端 / B 端 / 图片代理路由
│   │   ├── core/                  # 配置、JWT 鉴权、限流、异常、trace_id 日志
│   │   ├── db/                    # MySQL / Milvus / Neo4j / MongoDB / MinIO / Redis 封装
│   │   ├── models/                # SQLAlchemy 2.0 ORM 模型
│   │   ├── schemas/               # Pydantic v2 请求/响应 DTO
│   │   ├── providers/             # 模型抽象层（LLM / Embedding / Reranker / MCP）
│   │   ├── graph/                 # LangGraph 编排、Milvus/Neo4j 混合检索、重排、Prompt、自校验
│   │   ├── ingestion/             # 统一转 MD、图片抽取、分块、向量与图谱入库
│   │   ├── services/              # M01/M02/M03/M06/M07/M08 业务服务层
│   │   └── tasks/                 # Celery 双队列（ingest_queue / maintenance_queue）与 Beat
│   └── pyproject.toml
├── frontend/                      # pnpm Monorepo（apps/c-web + apps/b-admin + packages/shared，无 TailwindCSS）
└── deploy/                        # Docker Compose（五库共用 MinIO + 应用编排）、Nginx 与 .env.example
```
