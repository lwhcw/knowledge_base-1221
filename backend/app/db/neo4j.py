from loguru import logger
from neo4j import AsyncDriver, AsyncGraphDatabase

from app.core.config import get_settings

_neo4j_driver: AsyncDriver | None = None

INIT_CYPHER_STATEMENTS = [
    "CREATE CONSTRAINT entity_uid IF NOT EXISTS FOR (e:TravelEntity) REQUIRE e.uid IS UNIQUE",
    "CREATE INDEX entity_name_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.name)",
    "CREATE INDEX entity_dest_idx IF NOT EXISTS FOR (e:TravelEntity) ON (e.destination_path)",
]


def get_neo4j_driver() -> AsyncDriver:
    global _neo4j_driver
    if _neo4j_driver is None:
        settings = get_settings()
        _neo4j_driver = AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )
    return _neo4j_driver


async def ensure_neo4j_constraints() -> None:
    driver = get_neo4j_driver()
    async with driver.session() as session:
        for stmt in INIT_CYPHER_STATEMENTS:
            await session.run(stmt)
    logger.info("Neo4j constraints and indexes verified.")


async def ping_neo4j() -> bool:
    driver = get_neo4j_driver()
    await driver.verify_connectivity()
    return True


async def close_neo4j() -> None:
    global _neo4j_driver
    if _neo4j_driver is not None:
        await _neo4j_driver.close()
        _neo4j_driver = None
