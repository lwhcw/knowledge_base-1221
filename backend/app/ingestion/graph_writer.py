"""M04 景区地名和特产美食图谱写入，导出 GraphWriter 供入库与清理操作版本关系。"""

from dataclasses import asdict
from time import time

from app.db.neo4j import get_neo4j_driver
from app.ingestion.kg_extractor import (
    ENTITY_TYPES,
    RELATION_TYPES,
    KGExtractionResult,
    is_allowed_relation,
)
from app.ingestion.vector_writer import DocIndexMeta


class GraphWriter:
    """按固定白名单写入实体和关系，所有关系都归属明确的文档版本。"""

    async def upsert_kg(
        self, kg: KGExtractionResult, meta: DocIndexMeta, initial_enabled: bool
    ) -> int:
        """在一个图数据库事务内写入整版本图谱并返回实写关系数。"""
        async with get_neo4j_driver().session() as session, await session.begin_transaction() as tx:
            # Cypher 语法只拼接固定枚举值，模型字段始终通过参数传入。
            for label in ENTITY_TYPES:
                rows = [entity for entity in kg.entities.values() if entity["label"] == label]
                if rows:
                    result = await tx.run(
                        f"""
                            UNWIND $rows AS row
                            MERGE (e:TravelEntity {{uid: row.uid}})
                            SET e:{label}, e.name = row.name, e.label = row.label,
                                e.destination_city = row.destination_city, e.updated_at = $now,
                                e.destination_path = coalesce(e.destination_path, row.destination_path)
                        """,
                        rows=rows,
                        now=int(time()),
                    )
                    await result.consume()
            count = 0
            for kind in RELATION_TYPES:
                # 复核本次抽取的两端，防止输入遗漏端点时匹配到历史共享节点。
                rows = [
                    {"src_uid": s, "dst_uid": t, "desc": desc}
                    for (s, t, rel), desc in kg.relations.items()
                    if rel == kind
                    and s != t
                    and is_allowed_relation(
                        kind,
                        kg.entities.get(s, {}).get("label", ""),
                        kg.entities.get(t, {}).get("label", ""),
                    )
                ]
                if rows:
                    result = await tx.run(
                        f"""
                            UNWIND $rows AS row
                            MATCH (s:TravelEntity {{uid: row.src_uid}}), (t:TravelEntity {{uid: row.dst_uid}})
                            MERGE (s)-[r:{kind} {{doc_id: $doc_id, version: $version}}]->(t)
                            SET r.visibility = $visibility, r.valid_from_ts = $valid_from_ts,
                                r.valid_to_ts = $valid_to_ts, r.category = $category,
                                r.destination_path = $destination_path, r.is_enabled = $enabled,
                                r.doc_title = $doc_title, r.desc = row.desc
                            RETURN count(r) AS written
                        """,
                        rows=rows,
                        enabled=initial_enabled,
                        **asdict(meta),
                    )
                    written = (await result.single(strict=True))["written"]
                    if written != len(rows):
                        raise RuntimeError("Neo4j 未确认整批关系写入")
                    count += written
            await tx.commit()
        return count

    async def set_version_enabled(self, doc_id: int, version: int, enabled: bool) -> int:
        """更新指定版本的关系状态并返回实际更新的边数。"""
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (:TravelEntity)-[r {doc_id: $doc_id, version: $version}]->(:TravelEntity)
                SET r.is_enabled = $enabled RETURN count(r) AS written
            """,
                doc_id=doc_id,
                version=version,
                enabled=enabled,
            )
            return (await result.single(strict=True))["written"]

    async def delete_by_version(self, doc_id: int, version: int) -> None:
        """删除指定版本的边，只检查这些边的端点是否已经成为孤立节点。"""
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (a:TravelEntity)-[r {doc_id: $doc_id, version: $version}]->(b:TravelEntity)
                DELETE r
                WITH collect(DISTINCT a) + collect(DISTINCT b) AS candidates
                UNWIND candidates AS node
                WITH DISTINCT node WHERE NOT (node)--()
                DELETE node
            """,
                doc_id=doc_id,
                version=version,
            )
            await result.consume()

    async def set_doc_enabled(self, doc_id: int, enabled: bool) -> int:
        """按文档 ID 批量更新全部版本关系的启停状态，供软删除时快速退出检索。"""
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (:TravelEntity)-[r {doc_id: $doc_id}]->(:TravelEntity)
                SET r.is_enabled = $enabled RETURN count(r) AS written
            """,
                doc_id=doc_id,
                enabled=enabled,
            )
            return (await result.single(strict=True))["written"]

    async def delete_by_doc(self, doc_id: int) -> None:
        """删除指定文档全部版本的关系，并仅对被删边端点候选集安全清理孤立节点。"""
        async with get_neo4j_driver().session() as session:
            result = await session.run(
                """
                MATCH (a:TravelEntity)-[r {doc_id: $doc_id}]->(b:TravelEntity)
                DELETE r
                WITH collect(DISTINCT a) + collect(DISTINCT b) AS candidates
                UNWIND candidates AS node
                WITH DISTINCT node WHERE NOT (node)--()
                DELETE node
            """,
                doc_id=doc_id,
            )
            await result.consume()
