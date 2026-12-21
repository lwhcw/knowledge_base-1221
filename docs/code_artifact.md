# 旅游掌柜智库（RAG）文档审查与详细设计修订建议

## 文档说明

本文档基于对以下三份上游文档的交叉审查整理而成，旨在消除架构细节冲突、收敛 V1 工程复杂度，供 **Antigravity** 在生成或修订详细设计（及同步回刷上游文档）时作为直接输入：

- `PRD-旅游掌柜智库需求文档.md`
- `ARCH-旅游掌柜智库RAG技术架构方案.md`
- `概要设计总纲-旅游掌柜智库.md`

---

## 一、高优先级冲突与工程隐患（P0，必须先拍板再落详细设计）

### 1. BGE-M3 稠密 + 稀疏向量与 OpenAI `/v1/embeddings` 协议不兼容

- **涉及文档**：概要设计总纲（第 2 节 D05、3.1、3.3） vs ARCH（第 4.2 节、第 6 节）
- **问题描述**：
  - 总纲明确采用本地 `BGE-M3` 一体输出 `dense_vector` + `sparse_vector` 写入 Milvus。
  - ARCH 第 6 节约定 Embedding 通过标准 OpenAI `/v1/embeddings` 接口调用。
  - **核心冲突**：标准 OpenAI `/v1/embeddings` 协议仅返回稠密向量数组，不支持返回 BGE-M3 的稀疏词权重（lexical weights）。若不明确接口契约，进入编码阶段会导致稀疏检索无法落地或接口报错。
- **推荐修订方案（二选一，建议选方案 A）**：
  - **方案 A（推荐，工程最简）**：Milvus 2.5+ 开启原生 **BM25 Full-Text Search** 自动生成 `sparse_vector`；本地 BGE-M3 仅负责输出 1024 维 `dense_vector`，完全兼容标准 OpenAI `/v1/embeddings` 协议（可直接用 TEI / Xinference / Ollama 启动）。
  - **方案 B**：在 `EmbeddingModel` 适配层中明确自定义 HTTP 协议（如 `POST /embed` 返回 `{"dense": [...], "sparse": {token_id: weight}}`），并配套基于 `FlagEmbedding` 的轻量 FastAPI 微服务，同时更新 ARCH 第 6 节协议说明。

### 2. 生成后自校验（Groundedness Check）与 `TTFT ≤ 2.5s` 指标冲突

- **涉及文档**：PRD（第 6 节） vs 概要设计总纲（第 7.2 节、第 10 节）
- **问题描述**：
  - PRD 要求本地检索链路流式回答首字延迟（TTFT）目标 `≤ 2.5s`。
  - 总纲 7.2 提出「先生成后校验」，且校验不通过时重试 1 次。若等待主 LLM 生成全文后再调用轻量 LLM 校验，最后才向前端推送正文，实际 TTFT 将达到 6–10 秒，与 PRD 指标直接冲突。
- **推荐修订方案**：
  - 在 **M05 智能问答引擎详细设计** 中明确分级流式策略，禁止全量请求阻塞首字：
    1. **高置信 KB 命中**（`top_score >= HIGH_CONFIDENCE_THRESHOLD`，如 `0.75`，可配置）：直接 SSE 流式推送正文，跳过阻塞式前置校验（可异步后台抽检落库用于可观测统计）。
    2. **中低置信 KB 命中或联网搜索回答**：可选走「先流式推送正文 → 后台完成校验 → 在 `done` 事件中返回校验标记（若不通过则前端展示“部分信息建议核实”提示）」，或仅在此分支启用非流式先校验再输出并显示「掌柜核对中」状态。

---

## 二、中优先级待锁定项（P1，避免编码阶段反复返工）

### 3. Reranker 模型名称与调用协议需核实并解耦

- **涉及文档**：概要设计总纲（第 3.1 节、第 11 节） vs ARCH（第 6 节）
- **问题描述**：
  - 文档中写明开发期使用阿里云百炼 `qwen3.7-text-rerank`。需在详设前核对阿里云百炼（DashScope）当前实际开放的准确 Model ID、接口 URL 与鉴权/返回体格式（DashScope Rerank 接口与 Cohere/OpenAI 格式存在差异）。
- **推荐修订方案**：
  - 在 **M09 模型与工具适配层详细设计** 中，明确 `BaseReranker` 的标准入参（`query`, `documents`, `top_n`）与出参（`index`, `relevance_score`），并将 DashScope 适配器与本地 vLLM/Xinference 适配器拆分为两个独立实现类，通过 `RERANK_PROVIDER` 切换；模型名称改为从 `.env` 读取，文档中标注“以百炼控制台实际可用 Model ID 为准”。

### 4. 文档统一转 Markdown 工具链过于臃肿

- **涉及文档**：概要设计总纲（第 4 节、第 11 节） vs ARCH（第 3 节、第 5.1 节）
- **问题描述**：
  - 当前文档同时列出了 `MarkItDown`、`Docling`、`MinerU`、`PyMuPDF4LLM`、`python-docx` 五套解析工具。其中 Docling 与 MinerU 依赖极重（涉及大型版面/OCR 模型与显存占用），V1 全量集成会导致 Docker 镜像体积膨胀和环境构建困难。
- **推荐修订方案**：
  - 在 **M04 文档入库流水线详细设计** 中收敛 V1 主力方案：
    - `.docx` / `.txt`：统一使用 `MarkItDown`（配合 `python-docx` 提取内嵌图片兜底）。
    - `.pdf`：V1 默认使用轻量级 `PyMuPDF4LLM`（提取文本、标题、表格与图片）。
    - 定义 `DocumentConverter` 抽象接口，将 `Docling` / `MinerU` 作为可选高级 PDF 引擎（通过配置开关或独立服务接入），不在 V1 基础镜像中强制安装。

### 5. MCP 联网搜索需锁定开发期默认 Provider

- **涉及文档**：概要设计总纲（第 2 节 D07、第 5.1 节） vs ARCH（第 3 节）
- **问题描述**：
  - 总纲 5.1 对比了 5 家搜索 Provider 但标注“暂不锁定”。进入编码阶段时，AI 需要确切的 MCP Server 连接方式（Streamable HTTP 还是 stdio）、Tool 名称与返回 JSON 字段映射才能写通联调代码。
- **推荐修订方案**：
  - 保持 `WebSearchTool` 接口可插拔，但在 **M09 详细设计** 中选定 **1 家开发期默认 Provider**（中文旅游场景建议优先锁定 **博查 Bocha** 或 **智谱 Web Search**），补全其具体的 MCP Server 配置示例、Tool 入参/出参字段映射以及超时/降级规则。

### 6. 前端技术栈与工程形态需统一

- **涉及文档**：ARCH（第 3 节） vs 概要设计总纲（第 2 节 D12、第 4 节）
- **问题描述**：
  - ARCH 第 3 节仍保留 `Vue 3 + TypeScript + Vite + TailwindCSS（或 React 18）`，与总纲已锁定的 `Vue 3 + TS + Vite + Element Plus（B 端）+ Vant 4（C 端）` 不一致。
  - 同时，Element Plus 与 Vant 4 若混在同一单页应用里，容易出现全局 CSS 样式与 rem/px 适配互相干扰。
- **推荐修订方案**：
  - 统一以总纲选型为准，清理 ARCH 中的 React 18 备选描述，并明确是否保留 TailwindCSS。
  - 在 **M10（C 端）/ M11（B 端）详细设计** 中明确前端工程结构：推荐在 `frontend/` 下采用 **Monorepo 或双目录（`frontend/c-web` 与 `frontend/b-admin`）** 或 **Vite 多入口（MPA）**，确保 B 端与 C 端依赖和样式完全隔离，同时复用公共 API/类型定义。

---

## 三、低优先级一致性与部署细节补充（P2）

### 7. 异步任务队列选型清理残留

- **涉及文档**：ARCH（第 3 节） vs 概要设计总纲（第 2 节 D11、第 4 节）
- **问题描述**：ARCH 写的是 `ARQ（基于 Redis）或 Celery + Redis`，总纲已锁定 `Celery 5 + Redis + Celery Beat`。
- **推荐修订方案**：统一为 `Celery 5 + Redis + Celery Beat`，并在详设中明确队列划分（如 `ingest_queue` 处理耗时解析与图谱抽取，`maintenance_queue` 处理定时过期巡检与旧版本清理），防止大文档解析阻塞清理任务。

### 8. 五库协同部署内存优化与 Neo4j 清理边界

- **涉及文档**：概要设计总纲（第 5 节、第 6.2 节） vs ARCH（第 4.3 节、第 4.5 节）
- **问题描述**：
  - 本地开发同时运行 MySQL + Milvus（含 etcd + MinIO）+ Neo4j + MongoDB + Redis 内存占用高（通常需 12–16GB）。
  - Neo4j 孤立节点清理时，若节点被多个文档引用，需要明确的 Cypher 判断条件避免误删有效实体。
- **推荐修订方案**：
  - 在部署详细设计中明确：**业务对象存储与 Milvus 强制共用同一个 MinIO 容器**（通过不同 Bucket 隔离：`milvus-bucket`、`kb-raw-docs`、`kb-parsed-md`、`kb-images`），并为各容器配置 `mem_limit` 与 `healthcheck` 启动依赖顺序。
  - 在 M04 详细设计中补全 Neo4j 版本清理 Cypher 规范：先按 `{doc_id, version}` 删除旧关系，再仅删除**没有任何剩余关系且不归属任何有效文档**的孤立节点。

---

## 四、给 Antigravity 的直接修改指令（可复制使用）

> 请对照《文档审查与详细设计修订建议-旅游掌柜智库.md》中的 8 条意见，同步更新正在生成的各模块详细设计（以及回刷 `ARCH` 与 `概要设计总纲` 中的不一致处）：
> 1. **Embedding 与稀疏向量**：采用【方案 A：Milvus 2.5 原生 BM25 + 本地 BGE-M3 Dense 走 OpenAI 协议 / 方案 B：自定义 HTTP 接口返回 dense+sparse，二选一请确认】，统一 M04、M05、M09 与 Milvus Schema 定义。
> 2. **自校验与流式延迟**：在 M05 中改为分级策略，保证高置信 KB 命中直出流式满足 `TTFT ≤ 2.5s`，避免全量请求阻塞首字。
> 3. **Reranker 与 MCP**：在 M09 中将 DashScope 与本地 Reranker 拆分为独立适配器，模型名配置化；锁定 1 家开发期默认 MCP 搜索 Provider（如博查）并补全 Tool 字段映射。
> 4. **解析工具链收敛**：在 M04 中将 V1 默认转 MD 方案收敛为 `MarkItDown` + `PyMuPDF4LLM`，`Docling`/`MinerU` 仅保留扩展接口。
> 5. **前后端与任务队列统一**：前端统一为 Vue 3 + TS + Vite（B 端 Element Plus、C 端 Vant 4），采用双目录或 Vite 多入口实现样式隔离；异步队列统一为 Celery 5 + Redis + Celery Beat 并拆分队列。
> 6. **部署与清理细节**：Docker Compose 中 Milvus 与业务共用同一 MinIO 实例（分 Bucket），补充容器内存限制与健康检查；M04 中给出 Neo4j 删旧边与安全清理孤立节点的准确 Cypher。
