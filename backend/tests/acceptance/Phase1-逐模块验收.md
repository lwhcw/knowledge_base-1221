# Phase 1 逐模块验收

按 **M01 → M02 → M07 → M09** 逐个核对。可以只运行当前模块的测试，看到结果后再继续。模块规范第 6 节列出的全部验收项，还需要结合下文标注的真实依赖逐项核对。

## 1. 在 Windows 本机单独运行

在项目根目录打开 PowerShell。先确认已有的 Python 3.11 项目虚拟环境可以运行 pytest。

```powershell
& .\.venv\Scripts\python.exe -m pytest --version
```

如果项目没有 `.venv`，用本机的 Python 3.11 创建并安装项目测试依赖。

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e '.\backend[dev]'
```

进入 `backend` 后，按下表运行当前模块对应的一条命令。测试用模拟依赖运行，无需启动虚拟机、Docker 或填入模型密钥。

```powershell
cd backend
```

| 模块 | 命令 | 绿色用例覆盖 |
| --- | --- | --- |
| M01 权限与账号 | `& ..\.venv\Scripts\python.exe -m pytest -q tests/test_m01.py` | 正确与错误密码、登出黑名单、数据库实时角色、访客限流与校验错误脱敏 |
| M02 字典 | `& ..\.venv\Scripts\python.exe -m pytest -q tests/test_m02.py` | C 端禁用父级剪枝、按别名检索保留祖先、拒绝跨级挂载、拒绝 staff 写入 |
| M07 图片代理 | `& ..\.venv\Scripts\python.exe -m pytest -q tests/test_m07.py` | 公开图片返回及缓存、匿名访问内部图片被拒绝、旧版/禁用/过期图拦截、管理预览与流资源释放 |
| M09 模型与 MCP | `& ..\.venv\Scripts\python.exe -m pytest -q tests/test_m09.py` | LLM JSON 容错和流、1024 维向量协议、精排分批、博查字段映射与主备切换 |

通过时结尾显示 `passed`。失败时先保留失败的用例名和断言输出。想定位到具体用例，可以追加 `-v`。

如果终端已经在仓库根目录，也可以直接用 pytest 指定测试文件。以下命令适用于 PowerShell 和 CMD。

```powershell
.\.venv\Scripts\python.exe -m pytest -q backend\tests\test_m01.py
```

## 2. 手动验证真实环境

### 启动本地 API

本地 API 启动会连接五库和 Redis。等虚拟机存储都可达后，参考 [环境变量模板](../../../deploy/.env.example)，把连接地址和密码填入 Windows 项目的 `deploy/.env`。从 `backend` 目录执行：

```powershell
& ..\.venv\Scripts\python.exe -m alembic upgrade head
& ..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

访问 [本地实例健康检查](http://127.0.0.1:8000/health)，六项存储状态应为 `ok`。再打开 [本地 Swagger](http://127.0.0.1:8000/docs) 逐模块验收。

### M01 登录、查自己、登出

1. 用测试账号调用 `POST /api/v1/b/auth/login`。成功应为 HTTP 200、`code=0`，并返回 `data.access_token`。
2. 使用 Swagger 的 **Authorize** 填入刚获得的令牌，再调用 `GET /api/v1/b/auth/me`。应返回当前用户和 `["public","internal"]`。
3. 调用 `POST /api/v1/b/auth/logout`，保持 Swagger 中同一个令牌，再调用 `GET /api/v1/b/auth/me`。应返回 HTTP 401、`code=40101`。

### M02 目的地树和品类

1. 重新以测试管理员登录。调用 `POST /api/v1/b/dict/destinations`，请求体填 `{"name":"验收测试省","level":"province"}`。返回路径应为 `/验收测试省`。
2. 用上一步的 `id` 作为 `parent_id`，再创建 `level="city"`、`name="验收测试市"`。调用 `GET /api/v1/b/dict/destinations/tree`，应看到两级父子节点。
3. 调用 `GET /api/v1/c/dict/categories`，应返回五个固定品类。如果要清理这次新增的测试数据，先删市节点，再删省节点。关联真实文档的路径同步到 Milvus、Neo4j 需要 Phase 2 的任务消费者。

### M07 图片代理

如果测试库已有和 MinIO 对象对应的图片记录，可以从 Swagger 调用 `GET /api/v1/common/images/{image_key}`。匿名请求当前有效的公开图应返回 HTTP 200 和 `Cache-Control: public, max-age=...`，其中 `max-age` 不超过 60 秒。匿名请求当前有效的内部图应返回 HTTP 403、`code=40301` 和 `Cache-Control: no-store`。测试库为空时，先运行 M07 离线测试。通过上传文档生成测试图片要等 Phase 2 入库。

### M09 上游连接

按 [环境变量模板](../../../deploy/.env.example) 填写 LLM、Embedding、Reranker 和 MCP 的地址与凭据，重启 API 后访问 [模型及存储健康检查](http://127.0.0.1:8000/api/v1/health)。确认 `data.providers` 中各项状态，配置为启用的 MCP 也应有正常响应。该接口会向配置的上游发出最小探活请求。如果只想验证请求格式或异常降级，运行 M09 离线测试。
