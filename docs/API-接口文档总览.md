# 旅游掌柜智库（RAG）API 接口文档总览

> **文档定位**：本文件汇总 [docs/specs/](file:///d:/class_file_info/knowledge_base-1221/docs/specs/README.md) 中 `00` 与 `M01–M08` 全部 REST / SSE 接口，供前后端联调与人工快速查阅。
>
> **实时交互式文档（后端启动后可用）**：
> - Swagger UI（在线调试）：`http://localhost:8000/docs`
> - ReDoc（排版阅读）：`http://localhost:8000/redoc`
> - OpenAPI JSON（可导入 Apifox / Postman）：`http://localhost:8000/openapi.json`

---

## 1. 通用约定

### 1.1 路由前缀与鉴权方式
| 端侧 | 路由前缀 | 鉴权 Header | 服务端派生范围 |
| :--- | :--- | :--- | :--- |
| 公共/健康 | `/health`、`/api/v1/common/*` | 按端点约定（图片代理支持可选 JWT 或短时签名 `?token=`） | `public` 放行；`internal` 强鉴权 |
| C 端游客 | `/api/v1/c/*` | `X-Session-Id: <visitor_id>`（匿名访客凭证，缺省自动签发并回传响应头） | 固定 `["public"]`（不可扩大） |
| B 端后台 | `/api/v1/b/*` | `Authorization: Bearer <JWT>` | 默认 `["public", "internal"]`（可显式收窄） |

### 1.2 统一 JSON 响应与分页格式
```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "items": [],
    "total": 100,
    "page": 1,
    "page_size": 20
  },
  "trace_id": "tr_20261221_8f9a2b1c"
}
```
> 每次响应均在 HTTP Header 回传 `X-Trace-Id`；C 端接口同时回传 `X-Session-Id`。

### 1.3 问答 SSE 流式协议（`POST /api/v1/{c,b}/chat/completions`）
- **Content-Type**：`text/event-stream; charset=utf-8`
- **成功时序**：`status*` → `meta` → `delta*` → `status(checking)?` → `done`
- **失败约定**：建流前失败返回 HTTP 4xx/5xx + 统一 JSON；建流后失败发送 `event: error` 并关闭连接；同一条流中 `done` 与 `error` **严格互斥**；客户端断开即取消上游生成且不保存半截回答。
- **事件载荷**：
  - `status`：`{"stage": "routing|retrieving|web_searching|generating|checking", "message": "..."}`
  - `meta`：`{"message_id": "...", "session_id": "...", "intent": "chitchat|travel_qa|realtime", "source_type": "kb|web|hybrid|none", "citations": [...]}`
  - `delta`：`{"content": "增量文本"}`
  - `done`：`{"message_id": "...", "latency_ms": 1820, "self_check_passed": true, "verification_warning": null}`
  - `error`：`{"code": 50001, "message": "...", "trace_id": "..."}`

### 1.4 全局业务错误码速查
| 错误码 | HTTP | 含义 | 错误码 | HTTP | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `0` | 200 | 成功 | `40301` | 403 | 无权访问资源（越权/内部图/他人会话） |
| `40001` | 400 | 参数校验失败 | `40302` | 403 | 角色权限不足（需 `admin`/`editor`） |
| `40002` | 400 | 不支持的文件格式或超 50MB | `40401` | 404 | 资源不存在 |
| `40003` | 400 | 有效期非法（`valid_to < valid_from`） | `40901` | 409 | 唯一键冲突（用户名/同级目的地重复） |
| `40004` | 400 | 字典被引用禁止删除 | `40902` | 409 | 文档解析/替换锁占用，请稍后重试 |
| `40101` | 401 | 未登录或 Token 无效/已登出 | `42901` | 429 | 请求过于频繁（限流） |
| `40102` | 401 | 用户名或密码错误 | `50001` | 500 | 系统内部错误 |
| `40103` | 401 | 账号已被禁用 | `50201/50202` | 502 | 上游模型 / MCP 服务调用失败 |

---

## 2. 公共与运维接口（Phase 0 / M07）

| Method & Path | 所属模块 | 鉴权 | 请求参数 / Body | 响应 / 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `GET /health` | Phase 0 | 无 | 无 | 并行探活 MySQL / Redis / Milvus / Neo4j / MongoDB / MinIO；全绿 200，异常 503 |
| `GET /api/v1/common/images/{image_key}` | [M07](./specs/M07-图片鉴权代理详细设计.md) | `public` 免鉴权；`internal`/管理预览需 JWT 或 `?token=` | Query: `token?`（HMAC 短时签名，绑定 `purpose`） | 返回图片二进制流；`public` 头 `public, max-age=min(60,剩余有效秒)`，`internal`/异常强制 `no-store` |
| `POST /api/v1/common/images/sign` | [M07](./specs/M07-图片鉴权代理详细设计.md) | B 端 JWT（`admin_preview` 限 `admin`/`editor`） | Body: `{image_keys: string[], purpose?: "online"|"admin_preview"}` | `data.items[]`: `[{image_key, visibility, url, expires_at}]` |

---

## 3. C 端游客接口（`/api/v1/c/*`，固定 `public`）

### 3.1 字典（只读，M02）
| Method & Path | 说明 | 请求参数 | 响应 `data` |
| :--- | :--- | :--- | :--- |
| `GET /api/v1/c/dict/destinations/tree` | 获取公开目的地三级树（禁用父节点自动剪枝） | 无 | `DestinationNode[]`（不含管理字段与别名） |
| `GET /api/v1/c/dict/categories` | 获取五大固定品类及启用子标签 | 无 | `CategoryItem[]` |

### 3.2 智能问答与多轮会话（M05 / M06）
| Method & Path | 说明 | 请求参数 / Body | 响应 `data` / 流 |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/c/chat/completions` | **C 端流式问答（SSE）**（限流 20次/分，联网 5次/分） | Body: `{session_id?, query, web_search_enabled=true, destination_path?, category?, strict_verify=false}` | SSE 事件流（`status* → meta → delta* → status(checking)? → done`） |
| `POST /api/v1/c/chat/sessions` | 新建 C 端会话（绑定 `visitor_id`） | Body: `{default_destination_path?, default_category?}` | `SessionItemResp` |
| `GET /api/v1/c/chat/sessions` | 查询当前访客会话列表（防匿名枚举） | Query: `session_ids`（**必填**，逗号分隔 1~50 个） | `{items: SessionItemResp[], total}` |
| `PATCH /api/v1/c/chat/sessions/{session_id}` | 重命名或更新默认筛选 | Body: `{title?, default_destination_path?, default_category?}` | `SessionItemResp` |
| `POST /api/v1/c/chat/sessions/{session_id}/clear` | 清空当前会话（写 `cleared_at`，不物理删证据） | 无 | `{session_id, cleared: true}` |
| `DELETE /api/v1/c/chat/sessions/{session_id}` | 软删除会话 | 无 | `{session_id, deleted: true}` |
| `GET /api/v1/c/chat/sessions/{session_id}/messages` | 分页加载历史消息（D3 保留正文、动态核验引用） | Query: `page=1`, `page_size=20`（最大 100） | `{items: MessageItemResp[], total, page, page_size}` |
| `GET /api/v1/c/chat/messages/{message_id}/citations/{index}` | 普通溯源原文二次核验（D3） | Path: `message_id`, `index` | 有效返回原文与元数据；已撤回/过期/转内部返 `40301`/`40401`（「来源资料已更新或下架」） |

### 3.3 自反馈（M08）
| Method & Path | 说明 | 请求参数 / Body | 响应 `data` |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/c/feedback` | 提交/修改回答反馈（按 `message_id + client_type` 幂等 Upsert，校验 `visitor_id` 归属） | Body: `{message_id, rating: "up"|"down", reason_tags?, comment?}` | `{feedback_id, rating, status}` |

---

## 4. B 端掌柜后台接口（`/api/v1/b/*`，需 JWT）

### 4.1 账号与鉴权（M01）
| Method & Path | 角色要求 | 说明 | 请求参数 / Body |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/b/auth/login` | 公开 | 账号密码登录，签发 JWT | Body: `{username, password}` → `{access_token, token_type, expires_in, user}` |
| `POST /api/v1/b/auth/logout` | 任意已登录 | 登出并将 `jti` 写入 Redis 黑名单 | 无 |
| `GET /api/v1/b/auth/me` | 任意已登录 | 获取当前用户信息与 `access_scope` | 无 |
| `PUT /api/v1/b/auth/password` | 任意已登录 | 修改个人密码（立即拉黑旧 JWT） | Body: `{old_password, new_password}` |
| `GET /api/v1/b/users` | `admin` | 分页查询后台用户 | Query: `keyword?, role?, status?, page=1, page_size=20` |
| `POST /api/v1/b/users` | `admin` | 创建后台账号 | Body: `{username, password, display_name, role}` |
| `PUT /api/v1/b/users/{id}` | `admin` | 编辑用户姓名/角色 | Body: `{display_name?, role?}` |
| `PATCH /api/v1/b/users/{id}/status` | `admin` | 启用/禁用用户（禁用立即失效旧 JWT） | Body: `{status: 0|1}` |
| `POST /api/v1/b/users/{id}/reset-password` | `admin` | 重置指定用户密码 | Body: `{new_password}` |

### 4.2 基础字典管理（M02）
| Method & Path | 角色要求 | 说明 | 请求参数 / Body |
| :--- | :--- | :--- | :--- |
| `GET /api/v1/b/dict/destinations/tree` | 任意已登录 | 获取完整目的地三级树（含禁用项） | Query: `include_disabled=true` |
| `GET /api/v1/b/dict/destinations` | 任意已登录 | 目的地扁平分页列表 | Query: `keyword?, level?, parent_id?, is_enabled?, page=1, page_size=20` |
| `POST /api/v1/b/dict/destinations` | `admin`/`editor` | 新增目的地节点（自动计算 `path`） | Body: `{parent_id?, name, level, aliases?, sort_order?, is_enabled?}` |
| `PUT /api/v1/b/dict/destinations/{id}` | `admin`/`editor` | 编辑目的地（改名级联更新后代 `path` 与文档） | Body: `{name?, aliases?, sort_order?, is_enabled?}` |
| `DELETE /api/v1/b/dict/destinations/{id}` | `admin`/`editor` | 删除目的地（有子节点或关联文档返 `40004`） | Path: `id` |
| `GET /api/v1/b/dict/categories` | 任意已登录 | 获取五大固定品类及全部子标签 | 无 |
| `POST /api/v1/b/dict/category-tags` | `admin`/`editor` | 新增品类子标签 | Body: `{category, tag_name, sort_order?, is_enabled?}` |
| `PUT /api/v1/b/dict/category-tags/{id}` | `admin`/`editor` | 编辑品类子标签 | Body: `{tag_name?, sort_order?, is_enabled?}` |
| `DELETE /api/v1/b/dict/category-tags/{id}` | `admin`/`editor` | 删除品类子标签 | Path: `id` |

### 4.3 知识库文档管理（M03，15 个文档端点和 2 个维护端点）
| Method & Path | 角色要求 | 说明 | 请求参数 / Body |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/b/documents` | `admin`/`editor` | 单文件上传（≤50MB，`.docx/.pdf/.md/.txt`）并投递入库 | `multipart/form-data`: `file`, `title`, `destination_id`, `category`, `visibility`, `valid_from`, `valid_to?`, `tags?`, `remark?` |
| `POST /api/v1/b/documents/batch` | `admin`/`editor` | 批量上传（≤20 文件，重复字段名 `files`） | `multipart/form-data`: 重复 `files` + 共享基础元数据 |
| `GET /api/v1/b/documents` | 任意已登录 | 多维筛选分页列表（含 `effective_status` 与临期≤7天高亮） | Query: `keyword?, destination_path?, category?, visibility?, effective_status?, parse_status?, expiring_soon?, page=1, page_size=20` |
| `GET /api/v1/b/documents/{doc_id}` | 任意已登录 | 文档详情与当前版本统计 | Path: `doc_id` |
| `GET /api/v1/b/documents/{doc_id}/markdown` | 任意已登录 | 预览转换后的标准 Markdown | Query: `version?` |
| `GET /api/v1/b/documents/{doc_id}/chunks` | 任意已登录 | 分页查看 Milvus 切片列表 | Query: `version?, page=1, page_size=20` |
| `GET /api/v1/b/documents/{doc_id}/images` | 任意已登录 | 文档内嵌图片列表（支持 `admin_preview` 预览） | Query: `version?` |
| `GET /api/v1/b/documents/{doc_id}/graph` | 任意已登录 | 预览抽取入 Neo4j 的实体与关系三元组 | Query: `version?` |
| `GET /api/v1/b/documents/{doc_id}/versions` | 任意已登录 | 文档版本历史列表 | Path: `doc_id` |
| `GET /api/v1/b/documents/{doc_id}/download` | 任意已登录 | 下载原文件或标准 Markdown | Query: `type=raw|md`, `version?` |
| `POST /api/v1/b/documents/{doc_id}/versions` | `admin`/`editor` | 上传新版本（D1 权威事务切换 + 分布式锁） | `multipart/form-data`: `file`, `remark?` |
| `PUT /api/v1/b/documents/{doc_id}` | `admin`/`editor` | 元数据编辑（零重向量化多库热同步 + 递增 `epoch`） | Body: `{title?, destination_id?, category?, tags?, visibility?, valid_from?, valid_to?, remark?}` |
| `PATCH /api/v1/b/documents/{doc_id}/status` | `admin`/`editor` | 启用/禁用文档（同步多库 + 递增 `epoch`） | Body: `{is_enabled: 0|1}` |
| `POST /api/v1/b/documents/{doc_id}/retry` | `admin`/`editor` | 失败重试入库 | Path: `doc_id` |
| `DELETE /api/v1/b/documents/{doc_id}` | `admin`/`editor` | 软删除并派发多库资产级联清理 | Path: `doc_id` |
| `POST /api/v1/b/maintenance/{operation}` | `admin` | 提交巡检、重建或清理任务，返回报告和 job_id | inspect 提交 `{}`，rebuild 和 cleanup 提交 `targets: [{doc_id, version}]`，限 1–100 份，cleanup 还需 `confirmation: "确认清理"` |
| `GET /api/v1/b/maintenance/{operation}` | `admin` | 查询 inspect、rebuild 或 cleanup 的最近报告，保留 7 天 | 可选查询参数 `job_id` 指定任务 |

### 4.4 B 端内部问答与会话（M05 / M06）
| Method & Path | 角色要求 | 说明 | 请求参数 / Body |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/b/chat/completions` | 任意已登录 | **B 端流式问答（SSE）**（支持 `visibility_filter` 模拟 C 端） | Body: `{session_id?, query, web_search_enabled=true, visibility_filter?: "all"|"public"|"internal", destination_path?, category?, strict_verify=false}` |
| `POST /api/v1/b/chat/sessions` | 任意已登录 | 新建 B 端会话 | Body: `{default_destination_path?, default_category?}` |
| `GET /api/v1/b/chat/sessions` | 任意已登录 | 分页查询当前用户会话列表 | Query: `keyword?, page=1, page_size=20` |
| `PATCH /api/v1/b/chat/sessions/{session_id}` | 任意已登录 | 重命名或更新默认筛选 | Body: `{title?, default_destination_path?, default_category?}` |
| `POST /api/v1/b/chat/sessions/{session_id}/clear` | 任意已登录 | 清空当前会话 | Path: `session_id` |
| `DELETE /api/v1/b/chat/sessions/{session_id}` | 任意已登录 | 软删除会话 | Path: `session_id` |
| `GET /api/v1/b/chat/sessions/{session_id}/messages` | 任意已登录 | 分页加载历史消息（D3 动态核验引用） | Query: `page=1, page_size=20, visibility_filter?` |
| `GET /api/v1/b/chat/messages/{message_id}/citations/{index}` | 任意已登录 | 普通溯源原文二次核验（D3） | Path: `message_id`, `index`; Query: `visibility_filter?` |

### 4.5 自反馈与知识缺口看板（M08）
| Method & Path | 角色要求 | 说明 | 请求参数 / Body / 响应关键字段 |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/b/feedback` | 任意已登录 | B 端内部问答提交/修改反馈 | Body: `{message_id, rating: "up"|"down", reason_tags?, comment?}` |
| `GET /api/v1/b/feedback/stats` | 任意已登录 | 看板统计与知识缺口 Top-N（Redis 缓存 60s） | Query: `days=7|30`, `client_type?`, `gap_top_n=10` → `{total_qa_count, up_rate, down_rate, web_search_ratio, reason_distribution, knowledge_gaps}` |
| `GET /api/v1/b/feedback` | 任意已登录 | 反馈明细分页列表 | Query: `status?, rating?, reason_tag?, client_type?, start_date?, end_date?, page=1, page_size=20` |
| `GET /api/v1/b/feedback/{feedback_id}` | `admin`/`editor` | **反馈不可变溯源详情**（忽略清空/删除，写 `feedback_audit_view` 审计日志） | Path: `feedback_id` → 含 `context_messages`、`citations`、`graph_context` 与关联文档当前状态 |
| `PATCH /api/v1/b/feedback/{feedback_id}/handle` | `admin`/`editor` | 处理反馈闭环（`pending` ↔ `resolved`/`ignored`） | Body: `{status: "resolved"|"ignored"|"pending", handle_note?}` |

---

## 5. 各模块详细契约直达
如需查看任意接口的完整 JSON 请求/响应示例、边界校验与 Given-When-Then 测试用例，请直达对应模块规格书：
- [00-公共基础与存储Schema规范.md](./specs/00-公共基础与存储Schema规范.md)
- [M01 账号与鉴权](./specs/M01-账号与鉴权详细设计.md) · [M02 基础字典](./specs/M02-基础字典详细设计.md) · [M03 知识库文档管理](./specs/M03-知识库文档管理详细设计.md) · [M05 智能问答引擎](./specs/M05-智能问答引擎详细设计.md)
- [M06 会话与记忆](./specs/M06-会话与记忆详细设计.md) · [M07 图片鉴权代理](./specs/M07-图片鉴权代理详细设计.md) · [M08 自反馈与知识缺口](./specs/M08-自反馈与知识缺口详细设计.md)
