"""Neo4j 5.x 图数据库异步驱动与约束初始化封装模块。

所属模块：Phase 0 公共基础（五库存储封装层）
核心职责：
    管理全局 `neo4j.AsyncDriver` 单例，幂等创建 `TravelEntity` 节点的唯一约束与检索索引，
    并提供连通性探活及优雅关闭能力。
核心对外导出：
    - INIT_CYPHER_STATEMENTS: 启动期幂等执行的图谱约束与索引 Cypher 清单
    - get_neo4j_driver: 懒加载获取全局 AsyncDriver 单例
    - ensure_neo4j_constraints: 幂等执行图谱唯一约束与索引初始化
    - ping_neo4j: Neo4j 连通性探活
    - close_neo4j: 关闭驱动并清理连接池
"""

from loguru import logger
from neo4j import AsyncDriver, AsyncGraphDatabase

from app.core.config import get_settings

_neo4j_driver: AsyncDriver | None = None

# 对应 docs/specs/00 第 4.3 节：使用 IF NOT EXISTS 保证多实例重启与重复初始化的幂等性
INIT_CYPHER_STATEMENTS = [
    "CREATE CONSTRAINT entity_uid IF NOT EXISTS FOR (e:TravelEntity) REQUIRE e.uid IS UNIQUE",
    "CREATE INDEX entity_name_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.name)",
    "CREATE INDEX entity_dest_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.destination_path)",
]


def get_neo4j_driver() -> AsyncDriver:
    """懒加载获取全局 Neo4j 异步驱动单例。

    返回值:
        AsyncDriver: 已配置 Bolt 连接与鉴权信息的异步驱动。
    副作用:
        首次调用时初始化模块级 `_neo4j_driver`。
    """
    global _neo4j_driver
    if _neo4j_driver is None:
        settings = get_settings()
        _neo4j_driver = AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )
    return _neo4j_driver


async def ensure_neo4j_constraints() -> None:
    """幂等创建 `TravelEntity` 唯一约束与检索索引。

    副作用:
        逐条执行 `INIT_CYPHER_STATEMENTS`，确保实体按 `uid` 合并去重与名称/目的地路径查询性能。
    异常:
        Neo4jError: 数据库连接失败或 Cypher 执行异常时向上抛出。
    """
    driver = get_neo4j_driver()
    async with driver.session() as session:
        for stmt in INIT_CYPHER_STATEMENTS:
            await session.run(stmt)
    logger.info("Neo4j constraints and indexes verified.")


async def ping_neo4j() -> bool:
    """校验 Neo4j Bolt 连接可用性。

    返回值:
        bool: `verify_connectivity()` 通过时返回 True。
    异常:
        Neo4jError / ServiceUnavailable: 连接不可达或鉴权失败时向上抛出。
    """
    driver = get_neo4j_driver()
    await driver.verify_connectivity()
    return True


async def close_neo4j() -> None:
    """优雅关闭 Neo4j 异步驱动并重置全局单例。

    副作用:
        释放底层 Bolt 连接池，防止应用退出时残留未关闭套接字。
    """
    global _neo4j_driver
    if _neo4j_driver is not None:
        await _neo4j_driver.close()
        _neo4j_driver = None
