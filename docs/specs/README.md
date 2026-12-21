# 旅游掌柜智库（RAG）模块详细设计总索引（AI 编码唯一依据）

> **使用方式**：编码任意模块时，**必须**先加载 [00-公共基础与存储Schema规范.md](./00-公共基础与存储Schema规范.md) + 目标模块详细设计文档。所有表名、字段、错误码、API 路径、SSE 事件协议、Redis Key 与目录放置均以本目录文档为准。

---

## 1. 文档清单

| 编号 | 文档 | 端侧 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **00** | [00-公共基础与存储Schema规范.md](./00-公共基础与存储Schema规范.md) | 全栈公共 | 工程目录树（含 pnpm Monorepo）、统一响应/SSE/错误码、`.env` 规范、五库（MySQL/Milvus 2.5+/Neo4j/MongoDB/共用 MinIO）+ Redis/Celery 双队列完整 Schema |
| **M01** | [M01-账号与鉴权详细设计.md](./M01-账号与鉴权详细设计.md) | B / 公共 | B 端 JWT 登录/登出黑名单/用户管理、C 端匿名 Session 与限流、`RequestContext`/`access_scope` 服务端强注、审计日志 |
| **M02** | [M02-基础字典详细设计.md](./M02-基础字典详细设计.md) | B / C(只读) | 省/市/景区三级目的地树（`path` 级联与防误删）、五大品类与子标签字典 |
| **M03** | [M03-知识库文档管理详细设计.md](./M03-知识库文档管理详细设计.md) | B | 单/批量上传、多维筛选与临期高亮、四维详情预览、版本替换、零重向量化元数据热同步、软删除与过期巡检 |
| **M04** | [M04-文档入库流水线详细设计.md](./M04-文档入库流水线详细设计.md) | 后台 Worker | 4 格式统一转标准 Markdown、图片去重存 MinIO、结构感知分块（表格保护）、BGE-M3 稠密向量（标准 OpenAI API）+ Milvus 2.5+ 原生中文 BM25 Function 入库、LLM 图谱抽取入 Neo4j、Celery 双队列（`ingest_queue`/`maintenance_queue`）先写后切与清理 |
| **M05** | [M05-智能问答引擎详细设计.md](./M05-智能问答引擎详细设计.md) | B / C | LangGraph 状态图、Milvus 2.5+（Dense + 原生中文 BM25）∥ Neo4j 权限过滤混合召回、RRF + `qwen3.7-text-rerank` 精排、默认开启联网开关 + Bocha MCP 兜底、分级非阻塞自校验（`done.verification_warning`）与 SSE 输出（`POST /api/v1/{c,b}/chat/completions`） |
| **M06** | [M06-会话与记忆详细设计.md](./M06-会话与记忆详细设计.md) | B / C | 会话 CRUD、跨端防越权、最近 6 轮/2000 Token 滑动窗口、首轮自动标题、不可变引用快照（清空不丢反馈证据） |
| **M07** | [M07-图片鉴权代理详细设计.md](./M07-图片鉴权代理详细设计.md) | B / C | `GET /api/v1/common/images/{image_key}` 流式代理、HMAC 短时签名、`public`/`internal` 强隔离与缓存头控制 |
| **M08** | [M08-自反馈与知识缺口详细设计.md](./M08-自反馈与知识缺口详细设计.md) | B / C | 点赞/点踩与原因幂等提交、近 7/30 天统计与知识缺口 Top-N、联动 MongoDB 全量溯源、处理状态闭环 |
| **M09** | [M09-模型与工具适配层详细设计.md](./M09-模型与工具适配层详细设计.md) | 公共 | `ChatModel` / `EmbeddingModel`（BGE-M3 稠密向量标准 OpenAI `/v1/embeddings`） / `RerankModel`（`qwen3.7-text-rerank`） / `WebSearchTool`（MCP，V1 默认博查 Bocha）统一接口与开发→生产零代码切换 |
| **M10** | [M10-C端前台详细设计.md](./M10-C端前台详细设计.md) | C 端 Web/H5 | pnpm Monorepo 独立应用（`frontend/apps/c-web` + `shared`，Vue 3 + Vant 4，无 TailwindCSS，挂载 `/c/`）：匿名会话、目的地/品类筛选、SSE 流式渲染（`POST /api/v1/c/chat/completions`）、非阻塞自校验提示与重新核对、`[n]` 角标与图片预览、默认开启联网开关、自反馈 |
| **M11** | [M11-B端后台详细设计.md](./M11-B端后台详细设计.md) | B 端 Web | pnpm Monorepo 独立应用（`frontend/apps/b-admin` + `shared`，Vue 3 + Element Plus + ECharts，无 TailwindCSS，挂载 `/b/`）：内部问答（模拟 C 端、`POST /api/v1/b/chat/completions`、非阻塞自校验提示）、知识库管理与 5 Tab 详情、反馈看板与闭环跳转、字典与账号 |

---

## 2. 推荐 AI 编码实施顺序（按依赖拓扑分层）

| 阶段 | 包含模块 | 阶段里程碑（可独立验证） |
| :--- | :--- | :--- |
| **Phase 0：基础设施与骨架** | `00`（Docker Compose、Alembic DDL、五库初始化、FastAPI 公共中间件） | 五库 + Redis 一键启动，`GET /health` 通过，MySQL 表与 Milvus/Neo4j/MongoDB 索引就绪 |
| **Phase 1：基础支撑层** | `M01` + `M02` + `M07` + `M09` | B 端可登录拿 JWT、维护目的地树；图片代理权限单测通过；LLM/BGE-M3/qwen3.7-text-rerank/MCP 联通测试通过 |
| **Phase 2：知识入库闭环** | `M03` + `M04` | 上传 `.docx`/`.pdf`/`.md`/`.txt` → 自动转 MD、提取图片、写 Milvus + Neo4j；版本替换与元数据热同步验收通过 |
| **Phase 3：在线问答与反馈闭环** | `M06` + `M05` + `M08` | C/B 端 SSE 问答、闲聊、权限隔离、默认联网兜底、自校验、多轮记忆与反馈溯源看板全链路验收通过 |
| **Phase 4：双端前端联调** | `M10` + `M11` | C 端 H5 与 B 端后台完整联调，跑通 PRD 第 7 节全部 5 项 V1 验收标准 |

---

## 3. 跨模块关键一致性铁律（编码必检，已纳入 V1.1 全部 D1–D5 决策）

1. **权限零越权与 6 点全链路复核**：`access_scope` 仅由 M01 服务端派生；覆盖 Milvus `expr`、Neo4j 逐跳 Cypher、M05 精排前 MySQL 批量实时核验（P0-01/02）、M06 普通历史引用动态校验与多轮记忆隔离（D3：已撤回/转内部资料不得通过历史记忆重新进入模型上下文）、M07 图片代理在线态与 `admin_preview` 双模式（D4：`public` 缓存 `min(60s, 剩余有效秒数)`、`internal` 与异常响应一律 `no-store`）、以及 Redis `tk:cache:qa:{epoch}:{client_type}:{scope}:...` 热点缓存与 `visitor_id` 访客归属隔离（D2/P0-03）。
2. **清空会话不丢反馈证据**：M06 清空会话仅更新 `cleared_at` 不物理删 `chat_messages`；M08 溯源详情忽略 `cleared_at` 与 `is_deleted`，校验 `admin`/`editor` 角色并写 `feedback_audit_view` 审计日志。
3. **版本替换权威生效点（D1）+ Celery 双队列隔离**：M04 首次入库与替换均先以 `is_enabled=False` 写完 Milvus/Neo4j/图片，确认新版可读后以**同一 MySQL 事务提交 `current_version` 为唯一生效点**，提交后递增 `tk:cache:qa:epoch`、屏蔽旧版并向 `maintenance_queue` 派发清理；Celery 严格拆分 `ingest_queue` 与 `maintenance_queue`。
4. **联网默认开启（Bocha MCP）+ 非阻塞自校验 + 精排独立降级（D5）**：M05 与 M10/M11 统一默认 `web_search_enabled=true`；SSE 严格遵循 `status* → meta → delta* → status(checking)? → done`（`done` 与 `error` 互斥，断开即取消上游生成）；Reranker 不可用时禁止写死 `0.50`，须按主路稠密余弦最高分 `>= RERANK_FALLBACK_DENSE_THRESHOLD` 独立判定命中。
5. **Milvus 2.5+ 中文 BM25 + Embedding 版本锁**：Milvus `travel_kb_chunks` 统一采用 BGE-M3 1024 维稠密向量（标准 OpenAI `/v1/embeddings`）+ Milvus 2.5+ 原生 BM25 Function（`content` 字段显式开启 `analyzer_params={"type": "chinese"}`）；M09 启动时校验 `.env` 与 Collection `description` 中的 `embed_model`/`version`/`dim`/`sparse=milvus_bm25_zh` 一致。
6. **前端 pnpm Monorepo 物理隔离与接口契约对齐**：C 端（`frontend/apps/c-web`，Vant 4，挂载 `/c/`）与 B 端（`frontend/apps/b-admin`，Element Plus + ECharts，挂载 `/b/`）独立构建与样式，**均不引入 TailwindCSS**；全部 10 处前后端路径与字段已与 M02/M03/M05/M06/M07/M08 对齐。
