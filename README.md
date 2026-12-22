# 旅游掌柜智库 · Travel KB

面向游客和旅行顾问的检索增强生成（RAG）问答系统。运营人员上传攻略、票价表和接驳说明，游客和员工就能用自然语言提问，沿着回答里的引用回到原文。系统覆盖**交通、景点、线路、美食、酒店**五类旅游资料。

[快速启动](#快速启动) · [体验一次问答](#体验一次问答) · [评测结果](#评测结果) · [API 文档](docs/API-接口文档总览.md) · [详细设计](docs/specs/README.md)

> **游客问**　从成都坐动车到九寨沟，在哪一站下车？出站后怎么去景区？
>
> **按示例资料作答**　在黄龙九寨站下车，出站后可乘景区直通车前往九寨沟沟口。[查看示例攻略中的交通对照表](backend/tests/datasets/golden_docs/03_成都至九寨沟交通接驳与三沟住宿全攻略_2026版.md)

同一份攻略更新了接驳方案，运营人员可以直接上传新版本。新版本准备期间，游客仍能查询旧版。切换完成后，新问答采用新版，历史回答中的旧引用会提示来源已更新或下架。

## 两个入口，一套知识库

| 使用者 | 入口 | 可以做什么 |
| --- | --- | --- |
| 游客 | C 端 `/c/` | 按目的地和品类提问，连续追问，查看公开资料原文和图片，反馈回答质量 |
| 旅行顾问 | B 端 `/b/chat` | 查询公开与内部资料，按可见范围筛选，核对回答依据 |
| 运营与管理员 | B 端 `/b/documents`、`/b/feedback` | 批量上传资料、替换版本、设置有效期，从反馈定位知识缺口并补充文档 |

游客通过匿名访客凭证管理自己的会话。员工使用 JWT 登录，后台按管理员、编辑和普通员工分配操作权限。服务端决定每次问答可用的资料范围，检索、缓存、历史记忆、引用和图片访问都要复核权限与时效。

## 工作原理

```mermaid
flowchart TB
    upload["B 端上传"] --> worker["Celery 解析与分块"]
    worker --> files[("MinIO 原件、正文与图片")]
    worker --> mv[("Milvus 语义与关键词索引")]
    worker --> kg[("Neo4j 地点与美食关系")]
    question["游客或员工提问"] --> plan["LangGraph 识别意图与改写问题"]
    plan --> search["混合检索"]
    mv --> search
    kg --> search
    search --> check["MySQL 权限与版本复核"]
    check --> rank["融合与精排"]
    rank --> answer["流式回答与引用"]
    rank -. 按需补充 .-> web["MCP 联网搜索"]
    web --> answer
```

- **保留文档结构。** PDF、DOCX 交给 MinerU 解析，TXT 先封装为临时 DOCX，Markdown 直接规范化。正文按章节切片，大表分段保留表头。原件、标准 Markdown 和图片分别存入 MinIO。
- **用两种方式找原文。** BGE-M3 把标题和正文编码为 1024 维向量，适合匹配意思相近的提问。Milvus 原生中文 BM25 匹配站名、景点名等关键词。Neo4j 从同一批原文补充地点、邻近关系和具名美食关联。
- **按问题选择来源。** 知识库优先。开启联网后，系统可为实时问题、路线规划或未命中的问题补充搜索结果，并区分知识库引用与网页来源。依据不足时会提示用户，回答还支持按来源重新核对。
- **支持追问和溯源。** MongoDB 保存会话、消息和引用快照。用户追问「出站后呢？」时，系统利用仍有权访问的上下文补全问题。运营人员可以从反馈追查当时的回答与依据。
- **按版本发布。** 新版索引先暂存，校验完成后由 MySQL 事务提交当前版本。Redis 更新问答缓存版本号，维护队列异步清理旧索引。管理员还可以巡检存储一致性、查看报告和重建所选向量索引。

## 快速启动

以下步骤使用 **Docker Compose、Node.js 和 pnpm**，从仓库根目录执行。Compose 启动应用和存储，模型推理服务需要单独准备。Nginx 直接挂载两个前端应用的构建产物。

### 1. 配置服务

首次使用时，将 [deploy/.env.example](deploy/.env.example) 复制为 `deploy/.env`。已有配置可直接核对下表。

| 配置项 | 用途 |
| --- | --- |
| `JWT_SECRET_KEY`、`INIT_ADMIN_USERNAME`、`INIT_ADMIN_PASSWORD` | 设置签名密钥和首次登录的管理员账号 |
| `MYSQL_*`、`NEO4J_*`、`MINIO_*` | 配置存储凭证，确保 `MYSQL_DSN` 与 MySQL 的用户名、密码和库名一致 |
| `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_LIGHT_MODEL`、`LLM_KG_MODEL` | 配置回答生成、意图识别和图谱抽取模型 |
| `EMBED_BASE_URL`、`EMBED_MODEL`、`EMBED_DIM` | 默认使用兼容 OpenAI 的 BGE-M3 服务。地址填到 `/v1`，确保 API 和入库 Worker 都能访问。维度为 `1024` |
| `RERANK_PROVIDER`、`RERANK_BASE_URL`、`RERANK_API_KEY`、`RERANK_MODEL` | 选择 DashScope 或本地兼容精排服务，填写可用模型 ID |
| `MINERU_MODE`、`MINERU_API_TOKEN` | 开发环境默认使用云端，启动前须填写 Token。测试和生产环境默认使用本地服务，生产环境只允许 `local`，用 `MINERU_LOCAL_BASE_URL` 指定内网地址 |
| `MCP_SEARCH_ENABLED`、`MCP_SEARCH_*` | 按需接入联网搜索，默认适配博查 MCP |

> **资料处理范围**　开发环境默认将 PDF、DOCX 和 TXT 提交给云端 MinerU API v4，包括标为「内部」的测试资料。Markdown 直接在本地规范化。导入敏感资料前，请核对解析、向量化、图谱抽取及问答模型实际使用的服务端点。

### 2. 构建两个前端

```sh
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
```

### 3. 启动存储、迁移数据库并运行应用

```sh
cd deploy
docker compose config --quiet
docker compose up -d --wait mysql redis minio etcd milvus neo4j mongodb
docker compose build api worker-ingest worker-maintenance beat
docker compose run --rm --no-deps api alembic upgrade head
docker compose up -d
docker compose ps
```

首次启动时，API 初始化存储结构、校验 Milvus 集合与向量模型配置，并在缺少管理员时创建初始账号。

| 本地入口 | 用途 |
| --- | --- |
| [游客问答](http://localhost/c/) · [员工后台](http://localhost/b/) | Nginx 提供两个前端，根路径默认进入游客端 |
| [交互式 API 文档](http://localhost:8000/docs) | 查看请求参数和响应结构 |
| [存储健康检查](http://localhost/health) | 检查 MySQL、Milvus、Neo4j、MongoDB、MinIO 和 Redis |
| [完整健康检查](http://localhost/api/v1/health) | 额外检查语言模型、向量模型、精排和 MCP 搜索服务 |

## 体验一次问答

1. 用 `deploy/.env` 中的初始管理员账号进入 [员工后台](http://localhost/b/login)。在「基础字典与账号」中选择或新建目的地「四川 → 九寨沟」。
2. 在「知识库管理」上传仓库中的 [九寨沟交通与住宿示例](backend/tests/datasets/golden_docs/03_成都至九寨沟交通接驳与三沟住宿全攻略_2026版.md)，选择对应目的地、交通品类和公开可见性，设置覆盖今天的有效期。
3. 等待文档入库完成，打开 [游客问答](http://localhost/c/chat)，关闭联网搜索，提问「去九寨沟坐动车在哪里下车？」。展开引用卡片，核对原文中的车站名称。
4. 在同一会话追问「出站后怎么到景区？」。再到后台把这份测试资料改为内部可见，分别在游客端和员工端新建会话提问，对比引用来源。

也可以从终端查看游客端的 SSE 事件流。以下示例适用于 Bash。

```bash
curl -iN http://localhost/api/v1/c/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"query":"去九寨沟坐动车在哪里下车？","web_search_enabled":false}'
```

首次请求可由服务端签发 `X-Session-Id`。连续追问时，在请求头中带回这份访客凭证，并在请求体中传入上一次 `meta` 事件返回的 `session_id`。前者标识访客，后者标识具体对话。

## 评测结果

仓库收录了 10 道旅游问答的 RAGAS 评测，覆盖大理 4 题、西安 3 题、九寨沟及成都接驳 3 题。下表为这组样本的等权均分，取值范围为 0 到 1。

| 评测记录 | 忠实度 | 回答相关性 | 回答正确性 | 上下文精确率 | 上下文召回率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [第 03 版自动评分](backend/tests/datasets/golden_query/test_result_03.csv) | 0.7875 | 0.8080 | 0.7532 | 0.9000 | 0.9000 |
| [最终版，含人工复核](backend/tests/datasets/golden_query/test_result_最终版.csv) | 1.0000 | 0.9090 | 0.8540 | 1.0000 | 1.0000 |

两行使用同一组问题，差异包含人工复核和舍入调整。回答正确性是连续评分。逐题答案、证据和复核说明见 [评测报告](docs/旅游掌柜智库-RAGAS最终测试报告.pdf)，评测入口见 [evaluate_ragas.py](backend/eval/evaluate_ragas.py)。

## 开发与测试

| 目录 | 职责 |
| --- | --- |
| [backend/app](backend/app/) | Python 3.11、FastAPI、SQLAlchemy、Pydantic。问答编排在 [graph](backend/app/graph/)，模型与工具适配在 [providers](backend/app/providers/) |
| [backend/app/ingestion](backend/app/ingestion/) · [tasks](backend/app/tasks/) | 文档转换、索引写入、Celery 5 入库与维护双队列、Beat 定时巡检 |
| [frontend](frontend/) | Vue 3、TypeScript、Vite、Pinia、Element Plus。后台使用 ECharts，双端共享 [SSE 客户端和渲染组件](frontend/packages/shared/) |
| [deploy](deploy/) | Compose、Nginx、环境变量模板和 [本机 BGE-M3 推理入口](deploy/local_bge_m3.py) |
| [backend/tests](backend/tests/) | pytest 用例、权限与时效回归场景、示例文档和评测数据 |

<details>
<summary>本地开发命令</summary>

以下命令均从仓库根目录执行。后端测试使用已激活的 Python 3.11 虚拟环境。

```sh
python -m pip install -e "./backend[dev]"
python -m pytest backend/tests
pnpm --dir frontend type-check
```

前端开发时，两个 Vite 服务都将 `/api` 代理到 `localhost:8000`。可在两个终端分别启动。

```sh
pnpm --dir frontend dev:c
pnpm --dir frontend dev:b
```

开发入口为 [游客端 5173](http://localhost:5173/c/) 和 [后台 5174](http://localhost:5174/b/)。

</details>

## 更多文档

[产品需求](docs/PRD-旅游掌柜智库需求文档.md) · [架构方案](docs/ARCH-旅游掌柜智库RAG技术架构方案.md) · [模块流程图](docs/diagrams/modules/README.md) · [知识库维护指南](docs/知识库维护交付记录.md) · [存储独立部署](deploy/cloud/README.md)
