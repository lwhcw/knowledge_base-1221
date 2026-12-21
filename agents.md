# AGENTS.md — 旅游掌柜智库（RAG）AI 编程规则

本项目为「旅游掌柜智库（RAG）」，面向旅游业务（交通、景点、线路、美食、酒店五大品类），采用 B 端管理与内部问答 + C 端游客问答的双端架构。所有参与编码、重构与测试的 AI Agent 必须严格遵守以下约束。

> **唯一编码依据**：编码任何模块前，**必须**先阅读 `docs/specs/00-公共基础与存储Schema规范.md` 及对应模块的 `docs/specs/Mxx-*.md`（总索引见 `docs/specs/README.md`）。所有表名、字段、错误码、API 路径、SSE 事件与目录放置均以 `docs/specs/` 为准。

## 1. 技术栈锁定（禁止擅自替换）

| 层级 | 锁定选型 |
| :--- | :--- |
| 后端 | Python 3.11 + FastAPI + Pydantic v2 + pydantic-settings + SQLAlchemy 2.0 (async) + aiomysql |
| 编排与工具 | LangGraph（主状态机）+ LangChain Core + 官方 Python `mcp` SDK |
| 异步任务 | Celery 5 + Redis + Celery Beat（强制拆分 `ingest_queue` 与 `maintenance_queue`） |
| 五库存储 | MySQL 8.0（业务/元数据）、**Milvus 2.5+**（稠密向量 + 原生 BM25 `chinese` 中文分词 + 标量过滤）、Neo4j 5.x（图谱）、MongoDB 7.x（会话记忆/引用快照）、MinIO（原文件/标准 MD/图片） |
| 前端 | pnpm Monorepo：Vue 3 + TypeScript + Vite + Pinia + Vue Router + Axios；`apps/b-admin` 用 Element Plus + ECharts，`apps/c-web` 面向 PC 桌面端采用 Element Plus（青绿 `#0f766e` 独立主题与四季代码特效），`packages/shared` 放共享组件与类型；**不引入 TailwindCSS** |
| 文档转 MD（V1） | **云端 `MinerU` API v4**（PDF、DOCX 直接解析，TXT 封装成临时 DOCX 后提交），已有 Markdown 直接规范化，保留 `DocumentConverter` 抽象接口。格式校验或解析最终失败时，B 端显示「文件格式不对，上传失败」 |
| 部署 | Docker Compose（五库 + Redis + 应用；业务与 Milvus 共用同一 MinIO 实例、独立 Bucket，均配 `mem_limit` 与 `healthcheck`） |

## 2. 不可违背的 5 条红线

### 红线 1：双端权限与有效期强制服务端注入
- `access_scope` 只能由后端根据鉴权结果生成：**C 端固定为 `["public"]`，B 端为 `["public", "internal"]`**（B 端仅在显式筛选时可通过 `visibility_filter` 收窄，C 端绝不可扩大）。
- **严禁信任前端传入的 `visibility`、`access_scope` 或 `is_internal` 参数。**
- 权限与有效期过滤必须覆盖全链路 6 个位置（检索、缓存、历史记忆、普通溯源、图片代理与审计边界）：
  1. **Milvus 检索 `expr`**：强制拼接 `visibility in access_scope and is_enabled == true and valid_from_ts <= {now_ts} and valid_to_ts >= {now_ts}`。
  2. **Neo4j Cypher 查询**：逐跳强制过滤关系属性 `r.visibility IN $access_scope AND r.is_enabled = true AND r.valid_from_ts <= $now AND r.valid_to_ts >= $now`（及目的地/品类筛选）。
  3. **MySQL 实时二次核验（P0-01/02）**：精排或生成前批量查 MySQL 核验候选 `(doc_id, version)` 匹配 `current_version`、`is_deleted = 0`、`is_enabled = 1`、`parse_status = 'ready'`、当前可见性与上海时区有效期；无法确认权限时一律排除。
  4. **普通溯源与多轮历史记忆（D3）**：普通历史页保留已生成正文，但引用卡片与溯源原文实时复核权限与时效（失效提示「来源资料已更新或下架」）；模型多轮记忆严格按 `effective_scope` 隔离，且即使范围未变，**已撤回或转为内部的资料也不得通过历史记忆重新进入模型上下文**；B 端反馈审计保留完整不可变快照并记录审计日志。
  5. **图片鉴权代理（`GET /api/v1/common/images/{image_key}`，D4）**：MinIO Bucket 保持 Private；在线访问强校验文档 `is_deleted = 0`、`is_enabled = 1`、`parse_status = 'ready'`、有效期内、`version == current_version` 并取图片与文档最严可见性；B 端管理预览历史/禁用图须持 `purpose=admin_preview` 短时签名。`internal` 强制 `Cache-Control: private, no-store`，`public` 设为 `public, max-age=min(60, 剩余有效秒数)`，鉴权失败（`403`/`40301`）及异常响应一律 `no-store`。
  6. **热点缓存与访客/会话归属（D2/P0-03）**：Redis 热点缓存 Key 必须包含 `{epoch}` 与 `effective_scope`（`tk:cache:qa:{epoch}:{client_type}:{scope}:{dest}:{cat}:{sha256}`），命中时复核来源权限与有效期；C 端保留 `X-Session-Id` 作为匿名访客凭证（`visitor_id`），聊天 `session_id` 独立生成并绑定该访客，所有列表/单会话/反馈/限流均强校验归属。

### 红线 2：模型与外部工具统一走 `providers/` 抽象层
- 业务代码（`api/`、`graph/`、`ingestion/`、`services/`、`tasks/`）**严禁直接 import 具体厂商 SDK**（如 `dashscope`、`openai`、`zhipuai` 等），只能依赖 `app/providers/` 定义的抽象接口：`ChatModel`、`EmbeddingModel`、`RerankModel`、`WebSearchTool`。
- 所有模型端点、API Key、模型名、置信度阈值（如 `RERANK_THRESHOLD`、`SELF_CHECK_SKIP_THRESHOLD`）必须通过 `pydantic-settings` 从 `.env` 读取，**禁止硬编码**，保证「开发云端 → 生产本地」零代码改动。
- **Embedding 与 Milvus 2.5 BM25 契约**：本地 `BGE-M3` 走标准 OpenAI `/v1/embeddings` 仅输出 1024 维 `dense_vector`；稀疏向量由 Milvus 2.5 原生 BM25 Function 基于 `content`（`analyzer_params={"type": "chinese"}`）自动计算，入库与 `upsert` 均**省略 `sparse_vector`**。启动时必须校验 Milvus Collection 描述中的 `embed_model`/`version`/`dim`/`sparse=milvus_bm25_zh` 与 `.env` 一致。
- **Reranker 与 MCP 契约**：`DashScopeRerankProvider` 与 `LocalCompatRerankProvider`（vLLM/Xinference/TEI）拆分为独立实现类，模型 ID 由 `.env` 配置（以百炼控制台实际可用 Model ID 为准）；`WebSearchTool` 开发期默认锁定博查（Bocha）MCP，保持可插拔与 10s 超时降级。

### 红线 3：文档入库、版本替换与元数据同步规范
- 所有文档（`.docx` / `.pdf` / `.md` / `.txt`）先统一转换为标准 Markdown 存入 MinIO `kb-parsed-md`，内嵌图片通过回调抽取去重后直传 `kb-images` 并在正文中统一使用 `![caption]({{IMG:img_uuid}})`，**严禁在 Markdown 中残留 Base64 图片**。
- **版本替换顺序（D1 权威生效点，零真空、零重复召回）**：加 Redis 分布式锁（`tk:lock:doc:{doc_id}`）→ 首次入库与替换均先以 **`is_enabled=False`** 写入新版本切片、图谱与图片 → 确认新版本在检索端可读（旧版本继续服务）→ **在同一 MySQL 事务中更新 `current_version`、版本状态、文件信息与解析状态（以事务提交为唯一生效点）** → 提交后递增 `tk:cache:qa:epoch`、屏蔽旧版本并向 `maintenance_queue` 派发异步清理任务（清理前再次确认目标版本已归档且非 `current_version`）。提交前失败保留旧版，提交后失败按已提交版本恢复。
- 修改文档元数据（可见性、有效期、启停、目的地、品类）时，**禁止重新向量化**，仅同步更新 Milvus 标量属性（`upsert` 保留原 `dense_vector`、省略 `sparse_vector`）、Neo4j 关系属性与 `kb_document_image.visibility`。

### 红线 4：接口与流式协议契约
- **路由前缀**：C 端 `/api/v1/c/*`，B 端 `/api/v1/b/*`，公共 `/api/v1/common/*`；双端流式问答路径统一为 `POST /api/v1/{c,b}/chat/completions`。
- **鉴权方式**：B 端使用 `Authorization: Bearer <JWT>`（登出写入 Redis 黑名单）；C 端使用 `X-Session-Id`（匿名 UUID）并接入 Redis 滑动窗口限流。
- **统一 JSON 响应**：`{"code": 0, "message": "ok", "data": ..., "trace_id": "..."}`。
- **问答 SSE 事件流**（`text/event-stream`）：
  - 成功时序：`status*` → `meta` → `delta*` → `status(checking)?` → `done`
  - 建流前失败：直接返回对应 HTTP 错误状态与统一 JSON 响应；建流后失败：已发送事件 → `error` → 关闭连接；同一条流中 `done` 与 `error` **严格互斥**；客户端断开时取消上游生成且不保存半截回答。
  - 五类事件载荷：`status`（阶段提示）、`meta`（`message_id`/`session_id`/`intent`/`source_type`/`citations`）、`delta`（文本增量 `content`）、`done`（`message_id`/`latency_ms`/`self_check_passed`/`verification_warning`）、`error`（`code`/`message`/`trace_id`）。
- **引用与图片协议**：正文事实引用使用 `[1]`、`[2]` 标注，图片引用使用 `{{IMG:img_xxx}}`，前端按 `meta.citations` 映射溯源卡片并将图片占位符渲染为鉴权代理组件。

### 红线 5：防幻觉、非阻塞自校验与来源严格区分
- 知识库问答仅依据检索上下文作答；Reranker 最高分低于 `RERANK_THRESHOLD` 时判定为未命中，绝不将低相关片段强行喂给 LLM 编造答案。
- 联网搜索默认开启（`web_search_enabled=true`）。知识库优先，未命中、强实时或旅游路线规划问题调用联网搜索补充。路线补充遵守联网开关；回答须区分 `[掌柜知识库]` 与 `[联网搜索]` 来源。
- 图谱仅抽取景区、景点及相关地名、具名特产与地方食物。关系限地名之间的地理关系及地点对具名美食的推荐或特产关联。行程顺序、换乘和耗时由有来源的线路资料支持。
- **严禁全量阻塞式全文校验破坏 `TTFT ≤ 2.5s` 目标**：高置信 KB 命中（`top_score >= SELF_CHECK_SKIP_THRESHOLD`）直接流式并跳过同步自校验；中低置信 KB 或联网回答同样直接流式推送，流式结束后尾随轻量校验，若不通过**不覆写已流式输出的正文**，仅在 `done` 事件返回 `self_check_passed: false` 与 `verification_warning` 提示条，由用户自主点击「基于来源重新核对」（`strict_verify: true`）。

## 3. 工程目录结构（与 `docs/specs/00` 严格一致）

```text
knowledge_base-1221/
├── AGENTS.md
├── docs/
│   ├── diagrams/                  # 可视化 JPG 与 src/ HTML 源码
│   └── specs/                     # 00 + M01~M11 详细设计（唯一编码依据）
├── backend/
│   ├── alembic/                   # MySQL 迁移脚本
│   ├── app/
│   │   ├── main.py                # FastAPI 入口与生命周期校验
│   │   ├── api/v1/                # b_* / c_* / common_* 路由
│   │   ├── core/                  # config, security, response, exceptions, rate_limit, trace, deps
│   │   ├── db/                    # mysql, milvus, neo4j, mongo, minio, redis 封装
│   │   ├── models/                # SQLAlchemy 2.0 ORM 模型
│   │   ├── schemas/               # Pydantic v2 请求/响应 DTO
│   │   ├── providers/             # ChatModel / EmbeddingModel / RerankModel / WebSearchTool
│   │   ├── graph/                 # LangGraph State、节点、混合检索、RRF、Prompt、自校验
│   │   ├── ingestion/             # 转 MD、图片抽取、分块、向量写入、图谱抽取、清理
│   │   ├── services/              # M01/M02/M03/M06/M07/M08 业务服务层
│   │   └── tasks/                 # Celery app、ingest_queue / maintenance_queue / Beat 任务
│   ├── tests/                     # pytest 单元与权限/验收集成测试
│   └── pyproject.toml
├── frontend/                      # pnpm Monorepo（无 TailwindCSS）
│   ├── pnpm-workspace.yaml
│   ├── packages/shared/           # 共享 TS 类型、SSE 客户端、MarkdownRenderer、图片鉴权工具
│   └── apps/
│       ├── c-web/                 # M10 C 端前台（PC 桌面端 Element Plus，构建至 /c/）
│       └── b-admin/               # M11 B 端后台（Element Plus + ECharts，构建至 /b/）
└── deploy/                        # docker-compose.yml / nginx/default.conf / .env.example
```

## 4. 编码与可观测性规范

- **中文注释与作用说明（强制）**：所有新建与修改的代码文件（后端 `.py`、前端 `.ts`/`.vue`、部署脚本）必须遵守 `docs/specs/00` 第 1.1 节注释规范：
  1. **文件头作用说明**：文件顶部写明本文件职责、所属模块（如 `Phase 0` / `M01`）及核心对外导出。
  2. **类与函数 Docstring**：公共类、路由函数、服务方法、工具函数必须使用中文 Docstring 说明核心作用、关键参数、返回值与主要异常/副作用。
  3. **关键逻辑行内注释**：涉及权限过滤红线、事务提交生效点、分布式锁、缓存失效、降级判据与资源释放处，必须写明设计意图（Why），禁止只写机械复述代码的废话注释。
- **异步优先**：FastAPI 路由与数据库/HTTP 客户端统一使用 async（`aiomysql`、`motor`、`httpx.AsyncClient`）；耗时 CPU/IO 解析任务一律交 Celery `ingest_queue`，维护清理与定时巡检交 `maintenance_queue`。
- **全链路追踪**：每次请求生成 `trace_id`，通过上下文变量注入 Loguru 结构化日志、API 响应、LangGraph 节点与 MongoDB `chat_messages`。
- **清空会话不丢反馈证据**：M06 清空会话仅写 `cleared_at`，不物理删除 `chat_messages`；M08 反馈溯源详情忽略 `cleared_at` 与 `is_deleted`。
- **优雅降级**：MCP 联网失败时自动降级为知识库/引导回答；Reranker 不可用时保留 RRF 排序，但**禁止硬编码固定命中分（D5）**，须按独立相关性判据（如主路稠密余弦最高分 `>= RERANK_FALLBACK_DENSE_THRESHOLD`）决定是否命中，未通过走未命中分支；Worker 任务支持 3 次指数退避重试并记录 `error_msg`。
- **前端样式隔离**：`apps/c-web`（青绿游客主题）与 `apps/b-admin`（深蓝后台主题）独立打包、独立样式作用域，禁止全局样式互相污染。

## 5. Vibe-Coding 开发与测试纪律

1. **契约先行**：任何模块编码前，先核对 `docs/specs/00` 与对应 `docs/specs/Mxx`，确认 DDL / Milvus Schema / Pydantic Schema / OpenAPI 定义一致后再写实现。
2. **按拓扑分阶段推进（与 `docs/specs/README.md` 一致）**：
   - **Phase 0**：基础设施与骨架（Docker Compose、Alembic DDL、五库初始化、FastAPI 公共中间件与 `/health`）
   - **Phase 1**：基础支撑层（`M01` 鉴权 + `M02` 字典 + `M07` 图片代理 + `M09` 模型/MCP 适配层）
   - **Phase 2**：知识入库闭环（`M03` 文档管理 + `M04` 统一转 MD 与双路入库流水线）
   - **Phase 3**：在线问答与反馈闭环（`M06` 会话记忆 + `M05` LangGraph 问答引擎 + `M08` 自反馈与缺口看板）
   - **Phase 4**：双端前端联调（`M10` C 端 H5 + `M11` B 端后台）
   禁止跨阶段大规模改动未涉及模块。
3. **测试守门**：以下场景必须具备自动化 `pytest` 用例，每次修改检索或权限代码后必须跑通：
   - C 端无法检索到 `internal` 文本、图谱关系、热点缓存或图片（图片代理返回 `403` / `40301`）。
   - `valid_to` 已过期或 `is_enabled = false` 的文档不出现在 C 端召回中。
   - 上传文档 v2 覆盖 v1 后，旧版本切片与图谱关系（及孤立节点）被安全清理，问答仅返回新版本信息且切换窗口无重复召回。
   - 联网开关关闭时，未命中/实时问题不编造，并引导开启联网搜索；高置信 KB 命中跳过同步自校验满足 `TTFT ≤ 2.5s`。
4. **变更克制与契约冲突处理**：不要擅自引入未列出的重型依赖（如 OCR 大模型、TailwindCSS、额外中间件）；项目规则约束开发与验收纪律，`docs/specs/00` 定义公共契约，各 `Mxx` 定义业务细节。发现冲突或需求模糊时，列明位置、影响与建议，确认后同步修订相关文档再开始受影响的实现。
5. **变更联动**：修改公共字段、接口、SSE 事件或缓存 Key 时，必须同步核对数据库迁移、部署配置、前后端契约、共享 TypeScript 类型与自动化测试。
6. **交付记录**：每次阶段或模块交付必须列出实际变更文件、依据章节、已执行测试及结果、未验证依赖和剩余风险；**未执行的测试不得标为通过**。
