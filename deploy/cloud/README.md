# 云端五库 + Redis 部署与接入说明

旅游掌柜智库（RAG）｜Phase 0 基础设施

本文件自包含：附录 A、B 分别是 `docker-compose.yml` 和 `.env.example` 的完整内容，只拿到这一份文件也能完成部署。

## 1. 部署范围

云端服务器只跑存储。应用（api、worker-ingest、worker-maintenance、beat、nginx）留在本地，通过网络连云端存储做测试。

| 组件 | 镜像 | 容器名 | 作用 |
| :--- | :--- | :--- | :--- |
| MySQL | `mysql:8.0` | tk-mysql | 业务与元数据 |
| Redis | `redis:7.2-alpine` | tk-redis | 缓存、Celery 队列、分布式锁 |
| MinIO | `minio/minio:RELEASE.2024-11-07T00-52-20Z` | tk-minio | 原文件、标准 MD、图片；与 Milvus 共用 |
| etcd | `quay.io/coreos/etcd:v3.5.16` | tk-etcd | Milvus 元数据 |
| Milvus | `milvusdb/milvus:v2.5.4` | tk-milvus | 稠密向量 + 原生中文 BM25 |
| Neo4j | `neo4j:5.26-community` | tk-neo4j | 图谱 |
| MongoDB | `mongo:7.0` | tk-mongodb | 会话记忆、引用快照 |

与本地 `deploy/docker-compose.yml` 相比，存储部分的结构、版本、内存上限和健康检查不变，只做了三处云端加固：Redis 和 MongoDB 启用鉴权、只映射后端需要的 6 个端口、全部容器开启日志轮转。

## 2. 服务器要求

- Linux x86_64（Ubuntu 22.04/24.04、Debian 12、Rocky 9 等）。
- Docker Engine 24 以上，Docker Compose v2（`docker compose version` 能输出版本）。
- 8 vCPU、16 GB 内存、100 GB SSD。容器内存上限合计约 6.8 GB，Milvus 和 Neo4j 占用最大。
- 测试机可达的固定 IP 或域名。

## 3. 端口

| 端口 | 服务 | 认证 | 后端变量 |
| :--- | :--- | :--- | :--- |
| 3306 | MySQL | 用户名 + 密码 | `MYSQL_DSN` |
| 6379 | Redis | 密码 | `REDIS_URL`、`CELERY_BROKER_URL`、`CELERY_RESULT_BACKEND` |
| 9000 | MinIO（S3 API） | Access Key + Secret Key | `MINIO_ENDPOINT` |
| 19530 | Milvus（gRPC） | 无 | `MILVUS_URI` |
| 7687 | Neo4j（Bolt） | 用户名 + 密码 | `NEO4J_URI` |
| 27017 | MongoDB | 用户名 + 密码 | `MONGO_URI` |

9001（MinIO 控制台）、7474（Neo4j 浏览器）、9091（Milvus 指标）默认不对外映射。排查时可在 `docker-compose.yml` 里临时放开，用完关闭。

## 4. 部署步骤

1. 建目录，放入文件。

   ```bash
   mkdir -p /opt/travel-kb-cloud && cd /opt/travel-kb-cloud
   ```

   把 `docker-compose.yml` 和 `.env` 放进来。`.env` 由 `.env.example` 复制得到。

2. 生成密码，填进 `.env`。

   ```bash
   openssl rand -hex 16
   ```

   每个 `CHANGE_ME` 各生成一次。只用十六进制，连接串里不会出现 `@`、`:`、`/`、`#` 这类需要转义的字符。

3. 启动。

   ```bash
   docker compose up -d
   ```

4. 等健康检查通过。

   ```bash
   docker compose ps
   ```

   7 个容器都应为 `healthy`。Milvus 首次启动约 1 分钟。

5. 按第 5 节验收。

6. 把第 7 节的连接信息回传。

## 5. 验收

在服务器上执行，`<...>` 换成 `.env` 里的实际密码。

| 组件 | 命令 | 期望 |
| :--- | :--- | :--- |
| MySQL | `docker exec tk-mysql mysql -u travel_kb -p'<MYSQL_PASSWORD>' -e "SHOW DATABASES LIKE 'travel_kb';"` | 列出 `travel_kb` |
| Redis | `docker exec tk-redis redis-cli -a '<REDIS_PASSWORD>' --no-auth-warning ping` | `PONG` |
| MinIO | `curl -fsS http://127.0.0.1:9000/minio/health/live` | 无报错 |
| Milvus | `docker exec tk-milvus curl -fsS http://localhost:9091/healthz` | `OK` |
| Neo4j | `docker exec tk-neo4j cypher-shell -u neo4j -p '<NEO4J_PASSWORD>' "RETURN 1 AS ok"` | `1` |
| MongoDB | `docker exec tk-mongodb mongosh -u root -p '<MONGO_ROOT_PASSWORD>' --authenticationDatabase admin --quiet --eval "db.adminCommand('ping').ok"` | `1` |

在测试机上确认 6 个端口可达：

```bash
for p in 3306 6379 9000 19530 7687 27017; do nc -vz <主机> $p; done
```

## 6. 谁建什么

云端不需要建表或建集合，结构由本地后端创建。

| 结构 | 创建方 |
| :--- | :--- |
| 数据库 `travel_kb`（utf8mb4） | 容器首次启动 |
| 业务表（8 张） | 本地后端执行 `alembic upgrade head` |
| MinIO 桶 `kb-raw-docs`、`kb-parsed-md`、`kb-images`（Private） | 后端启动，或 `python -m app.db.init_all` |
| MinIO 桶 `milvus-bucket` | Milvus 启动时自动创建 |
| Milvus 集合 `travel_kb_chunks`（1024 维 + 中文 BM25） | 后端启动 |
| Neo4j 唯一约束与索引 | 后端启动 |
| MongoDB 索引 | 后端启动 |
| 初始管理员账号 | `python -m app.db.init_all` |

## 7. 回传的连接信息

- 主机地址（IP 或域名）。
- 第 3 节的 6 个端口是否已对测试机放行。
- `.env` 里的全部密码，走加密渠道。

本地 `deploy/.env` 的对应写法，`<主机>` 和密码换成实际值：

```env
MYSQL_DSN=mysql+aiomysql://travel_kb:<MYSQL_PASSWORD>@<主机>:3306/travel_kb?charset=utf8mb4
MILVUS_URI=http://<主机>:19530
NEO4J_URI=bolt://<主机>:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=<NEO4J_PASSWORD>
MONGO_URI=mongodb://root:<MONGO_ROOT_PASSWORD>@<主机>:27017/travel_kb?authSource=admin
MINIO_ENDPOINT=<主机>:9000
MINIO_ACCESS_KEY=<MINIO_ACCESS_KEY>
MINIO_SECRET_KEY=<MINIO_SECRET_KEY>
REDIS_URL=redis://:<REDIS_PASSWORD>@<主机>:6379/0
CELERY_BROKER_URL=redis://:<REDIS_PASSWORD>@<主机>:6379/1
CELERY_RESULT_BACKEND=redis://:<REDIS_PASSWORD>@<主机>:6379/2
```

## 8. 安全要求

- 防火墙（云厂商安全组加系统防火墙）只放行测试机的公网 IP 到第 3 节的 6 个端口，其余全部拒绝。
- Milvus 19530 没有鉴权，能连上的人就能读写整个向量库，只能靠防火墙限制。
- 这些连接都是明文：MySQL、Redis、Milvus gRPC、Bolt、MongoDB、MinIO HTTP 都没有开 TLS。测试机和服务器之间建议走 VPN 或内网；公网裸连时，密码和数据都可能被链路上的中间人看到。
- `.env` 含明文密码，不要提交到任何代码仓库。

## 9. 常见问题

- **改 `.env` 里的密码后不生效**：MySQL、MongoDB、Neo4j 的账号只在数据卷首次创建时初始化。要重置就 `docker compose down` 后删除对应数据卷再启动，数据会一起丢失。
- **Neo4j 启动失败并提示密码**：密码至少 8 位。
- **MinIO 启动失败**：Access Key 至少 3 位，Secret Key 至少 8 位。
- **容器反复重启**：`docker compose logs <服务名>` 看最后的报错。

## 附录 A：docker-compose.yml

```yaml
# ==============================================================================
# 旅游掌柜智库（RAG）云端存储部署：五库 + Redis（不含 api / worker / beat / nginx）
#
# 所属模块：Phase 0 基础设施
# 作用：在一台云端服务器上按 docs/specs/00 第 4 节的五库结构部署存储，供本地后端远程接入测试。
# 与本地 deploy/docker-compose.yml 的关系：存储部分的结构、镜像版本、mem_limit、healthcheck 保持一致，
#   仅做云端必要的加固：
#   1. Redis、MongoDB 启用鉴权（本地开发版未开）。
#   2. 只映射后端需要的 6 个端口；MinIO 控制台、Neo4j 浏览器、Milvus 指标端口默认不对外。
#   3. 全部容器开启日志轮转，避免日志写满磁盘。
# 用法：与 .env 放在同一目录，执行 `docker compose up -d`；验收与接入见同目录 README.md。
# 安全：Milvus 2.5 Standalone 在本配置下没有鉴权，19530 端口必须由防火墙限制来源 IP。
# ==============================================================================

# 所有服务共用的日志轮转配置（YAML 锚点）
x-logging: &default-logging
  driver: json-file
  options:
    max-size: "50m"
    max-file: "3"

services:
  # ==================== 关系数据库：MySQL 8.0 ====================
  mysql:
    image: mysql:8.0
    container_name: tk-mysql
    restart: unless-stopped
    mem_limit: 1g
    logging: *default-logging
    environment:
      MYSQL_ROOT_PASSWORD: "${MYSQL_ROOT_PASSWORD:?必须在 .env 中设置}"
      MYSQL_DATABASE: ${MYSQL_DATABASE:-travel_kb}
      MYSQL_USER: ${MYSQL_USER:-travel_kb}
      MYSQL_PASSWORD: "${MYSQL_PASSWORD:?必须在 .env 中设置}"
      TZ: Asia/Shanghai
    command:
      - --character-set-server=utf8mb4
      - --collation-server=utf8mb4_0900_ai_ci
      - --default-authentication-plugin=mysql_native_password
      - --innodb-buffer-pool-size=256M
    ports:
      - "3306:3306"
    volumes:
      - mysql_data:/var/lib/mysql
    healthcheck:
      test: ["CMD-SHELL", "mysqladmin ping -h 127.0.0.1 -u$$MYSQL_USER -p$$MYSQL_PASSWORD --silent"]
      interval: 10s
      timeout: 5s
      retries: 10
      start_period: 20s

  # ==================== 缓存与消息队列：Redis 7 ====================
  redis:
    image: redis:7.2-alpine
    container_name: tk-redis
    restart: unless-stopped
    mem_limit: 256m
    logging: *default-logging
    environment:
      # 仅供容器内健康检查读取；服务端的密码由下方 --requirepass 传入
      REDIS_PASSWORD: "${REDIS_PASSWORD:?必须在 .env 中设置}"
    command:
      - redis-server
      - --appendonly
      - "yes"
      - --maxmemory
      - 192mb
      - --maxmemory-policy
      - allkeys-lru
      - --requirepass
      - "${REDIS_PASSWORD:?必须在 .env 中设置}"
    ports:
      - "6379:6379"
    volumes:
      - redis_data:/data
    healthcheck:
      test: ["CMD-SHELL", "redis-cli -a \"$$REDIS_PASSWORD\" --no-auth-warning ping | grep -q PONG"]
      interval: 10s
      timeout: 3s
      retries: 5

  # ==================== 对象存储：MinIO（业务与 Milvus 共用，分 Bucket 隔离） ====================
  minio:
    image: minio/minio:RELEASE.2024-11-07T00-52-20Z
    container_name: tk-minio
    restart: unless-stopped
    mem_limit: 512m
    logging: *default-logging
    environment:
      MINIO_ROOT_USER: "${MINIO_ACCESS_KEY:?必须在 .env 中设置}"
      MINIO_ROOT_PASSWORD: "${MINIO_SECRET_KEY:?必须在 .env 中设置}"
    command: server /data --console-address ":9001"
    ports:
      - "9000:9000"
      # 9001 控制台默认不对外映射；确需排查时临时放开 "9001:9001"，用完关闭
    volumes:
      - minio_data:/data
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9000/minio/health/live"]
      interval: 10s
      timeout: 5s
      retries: 5

  # ==================== Milvus 元数据存储：etcd ====================
  etcd:
    image: quay.io/coreos/etcd:v3.5.16
    container_name: tk-etcd
    restart: unless-stopped
    mem_limit: 512m
    logging: *default-logging
    environment:
      - ETCD_AUTO_COMPACTION_MODE=revision
      - ETCD_AUTO_COMPACTION_RETENTION=1000
      - ETCD_QUOTA_BACKEND_BYTES=4294967296
      - ETCD_SNAPSHOT_COUNT=50000
    command: >
      etcd
      -advertise-client-urls=http://etcd:2379
      -listen-client-urls=http://0.0.0.0:2379
      --data-dir=/etcd
    volumes:
      - etcd_data:/etcd
    healthcheck:
      test: ["CMD", "etcdctl", "endpoint", "health"]
      interval: 15s
      timeout: 10s
      retries: 5

  # ==================== 向量数据库：Milvus 2.5+ Standalone（原生中文 BM25） ====================
  milvus:
    image: milvusdb/milvus:v2.5.4
    container_name: tk-milvus
    restart: unless-stopped
    mem_limit: 2g
    logging: *default-logging
    command: ["milvus", "run", "standalone"]
    security_opt:
      - seccomp:unconfined
    environment:
      ETCD_ENDPOINTS: etcd:2379
      MINIO_ADDRESS: minio:9000
      MINIO_ACCESS_KEY_ID: "${MINIO_ACCESS_KEY:?必须在 .env 中设置}"
      MINIO_SECRET_ACCESS_KEY: "${MINIO_SECRET_KEY:?必须在 .env 中设置}"
      MINIO_BUCKET_NAME: ${MILVUS_BUCKET:-milvus-bucket}
      MINIO_USE_SSL: "false"
    ports:
      - "19530:19530"
      # 9091 指标/健康检查端口只在容器网络内使用，不对外映射
    volumes:
      - milvus_data:/var/lib/milvus
    depends_on:
      etcd:
        condition: service_healthy
      minio:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9091/healthz"]
      interval: 20s
      timeout: 10s
      retries: 10
      start_period: 45s

  # ==================== 图数据库：Neo4j 5.x Community ====================
  neo4j:
    image: neo4j:5.26-community
    container_name: tk-neo4j
    restart: unless-stopped
    mem_limit: 1536m
    logging: *default-logging
    environment:
      NEO4J_AUTH: ${NEO4J_USER:-neo4j}/${NEO4J_PASSWORD:?必须在 .env 中设置}
      NEO4J_server_memory_heap_initial__size: 256m
      NEO4J_server_memory_heap_max__size: 512m
      NEO4J_server_memory_pagecache_size: 256m
    ports:
      - "7687:7687"
      # 7474 浏览器界面默认不对外映射；确需排查时临时放开 "7474:7474"，用完关闭
    volumes:
      - neo4j_data:/data
    healthcheck:
      test: ["CMD-SHELL", "wget --no-verbose --tries=1 --spider http://localhost:7474 || exit 1"]
      interval: 15s
      timeout: 10s
      retries: 10
      start_period: 30s

  # ==================== 会话与引用快照存储：MongoDB 7.x ====================
  mongodb:
    image: mongo:7.0
    container_name: tk-mongodb
    restart: unless-stopped
    mem_limit: 1g
    logging: *default-logging
    environment:
      MONGO_INITDB_ROOT_USERNAME: ${MONGO_ROOT_USER:-root}
      MONGO_INITDB_ROOT_PASSWORD: "${MONGO_ROOT_PASSWORD:?必须在 .env 中设置}"
    ports:
      - "27017:27017"
    volumes:
      - mongo_data:/data/db
    healthcheck:
      # 必须用 CMD-SHELL：exec 形式不会展开 $$VAR，账号密码会原样传给 mongosh 导致永远不健康
      test:
        [
          "CMD-SHELL",
          "mongosh -u \"$$MONGO_INITDB_ROOT_USERNAME\" -p \"$$MONGO_INITDB_ROOT_PASSWORD\" --authenticationDatabase admin --eval \"db.adminCommand('ping')\"",
        ]
      interval: 15s
      timeout: 10s
      retries: 5
      start_period: 20s

volumes:
  mysql_data:
  redis_data:
  minio_data:
  etcd_data:
  milvus_data:
  neo4j_data:
  mongo_data:
```

## 附录 B：.env.example

```env
# ==============================================================================
# 旅游掌柜智库（RAG）云端存储部署参数模板
# 复制本文件为同目录下的 .env，把所有 CHANGE_ME 换成随机强密码后再执行 docker compose up -d
# 生成密码：openssl rand -hex 16   （只用十六进制，避免连接串里出现 @ : / # 等需要转义的字符）
# 注意：.env 只在数据卷首次创建时生效；改完密码后要删除对应数据卷才会重新初始化
# ==============================================================================

# ---------- MySQL 8.0 ----------
MYSQL_ROOT_PASSWORD=CHANGE_ME_mysql_root
MYSQL_DATABASE=travel_kb
MYSQL_USER=travel_kb
MYSQL_PASSWORD=CHANGE_ME_mysql_app

# ---------- MinIO（业务三桶与 Milvus 内部桶共用；Access Key ≥ 3 位，Secret Key ≥ 8 位） ----------
MINIO_ACCESS_KEY=CHANGE_ME_minio_ak
MINIO_SECRET_KEY=CHANGE_ME_minio_sk
MILVUS_BUCKET=milvus-bucket

# ---------- Neo4j 5.x（密码 ≥ 8 位） ----------
NEO4J_USER=neo4j
NEO4J_PASSWORD=CHANGE_ME_neo4j

# ---------- MongoDB 7.x ----------
MONGO_ROOT_USER=root
MONGO_ROOT_PASSWORD=CHANGE_ME_mongo_root

# ---------- Redis 7 ----------
REDIS_PASSWORD=CHANGE_ME_redis
```
