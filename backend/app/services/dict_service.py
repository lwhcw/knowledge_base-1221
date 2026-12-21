"""M02 字典服务，导出固定品类与目的地层级、标签和别名操作。"""

import asyncio

from kombu.exceptions import OperationalError
from loguru import logger
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import BusinessError, ErrorCode
from app.core.response import PageData
from app.models.dictionary import DictCategoryTag, DictDestination
from app.models.document import KbDocument
from app.schemas.dict import DestinationItemResponse, DestinationTreeNode
from app.services.audit_service import AuditService
from app.tasks.celery_app import celery_app

FIXED_CATEGORIES = tuple(
    {"code": code, "name": name, "sort_order": index}
    for index, (code, name) in enumerate(
        [
            ("traffic", "交通"),
            ("scenic", "景点"),
            ("route", "线路"),
            ("food", "美食"),
            ("hotel", "酒店"),
        ],
        1,
    )
)


def _aliases(name: str, items: list[str] | None) -> list[str]:
    """去空白、重复与自身名称，并校验规范化后的别名。"""
    aliases = list(dict.fromkeys(item.strip() for item in items or []))
    aliases = [item for item in aliases if item and item != name]
    if len(aliases) > 20 or any(len(item) > 64 or "/" in item for item in aliases):
        raise BusinessError(ErrorCode.VALIDATION_ERROR, "别名超限或包含 /")
    return aliases


async def _locked(db, model, key: int):
    """锁住需要写入的字典行，不存在时抛出 40401。"""
    row = await db.get(model, key, with_for_update=True, populate_existing=True)
    if row is None:
        raise BusinessError(ErrorCode.NOT_FOUND, "字典记录不存在")
    return row


async def _flush_unique(db) -> None:
    """由唯一索引兜底并发查重，将重名统一映射为 40901。"""
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise BusinessError(ErrorCode.CONFLICT, "字典名称已存在") from None


async def _check_name(db, name: str, parent_id: int | None, exclude_id: int | None = None):
    """提前检查同级目的地重名，数据库唯一键负责并发兜底。"""
    stmt = select(DictDestination.id).where(
        DictDestination.parent_id_norm == (parent_id or 0), DictDestination.name == name
    )
    if exclude_id is not None:
        stmt = stmt.where(DictDestination.id != exclude_id)
    if await db.scalar(stmt) is not None:
        raise BusinessError(ErrorCode.CONFLICT, "同级目的地名称已存在")


async def _audit(db, ctx, action: str, target_id: int, detail=None):
    """将字典变更日志加入同一数据库事务。"""
    await AuditService.record(
        db,
        user_id=ctx.user_id,
        action=action,
        target_type="dictionary",
        target_id=target_id,
        detail=detail,
        ip=ctx.ip,
        trace_id=ctx.trace_id,
    )


async def _publish_path_sync(documents: list[tuple], trace_id: str) -> None:
    """按 M04 任务契约派发已提交的文档路径变更，交由维护队列消费。"""
    for doc_id, version, path in documents:
        try:
            await asyncio.to_thread(
                celery_app.send_task,
                "app.tasks.ingest_tasks.sync_metadata_task",
                args=(doc_id, version, {"destination_path": path}, trace_id),
                queue="maintenance_queue",
                retry_policy={"max_retries": 3},
            )
        except (OperationalError, OSError) as exc:
            # 此时 MySQL 已提交，记录文档 ID 供维护补偿，禁止重做路径写入。
            logger.bind(doc_id=doc_id, version=version, error_type=type(exc).__name__).error(
                "目的地路径同步任务派发失败"
            )


class DictService:
    """管理三级树、固定品类子标签及下游检索的别名索引。"""

    @staticmethod
    async def get_destination_tree(
        db, *, include_disabled: bool, keyword: str | None = None
    ) -> list[DestinationTreeNode]:
        """一次查询生成有序树，关键字命中保留祖先，禁用祖先剪枝。"""
        stmt = select(DictDestination).order_by(DictDestination.sort_order, DictDestination.id)
        if not include_disabled:
            stmt = stmt.where(DictDestination.is_enabled == 1)
        nodes = {row.id: DestinationTreeNode.model_validate(row) for row in await db.scalars(stmt)}
        selected = nodes
        if keyword and keyword.strip():
            matching = {}
            term = keyword.strip().casefold()
            for node in nodes.values():
                if any(term in value.casefold() for value in [node.name, *node.aliases]):
                    current = node
                    while current and current.id not in matching:
                        matching[current.id] = current
                        current = nodes.get(current.parent_id)
            selected = matching
        roots = []
        for node in nodes.values():
            if node.id not in selected:
                continue
            if node.parent_id is None:
                roots.append(node)
            elif parent := selected.get(node.parent_id):
                parent.children.append(node)
        return roots

    @staticmethod
    async def list_destinations(db, query) -> PageData[DestinationItemResponse]:
        """获取稳定排序的目的地分页，按层级、状态、名称或别名筛选。"""
        filters = [
            getattr(DictDestination, name) == value
            for name, value in query.model_dump(
                include={"parent_id", "level", "is_enabled"}, exclude_none=True
            ).items()
        ]
        if query.keyword:
            filters.append(
                or_(
                    DictDestination.name.contains(query.keyword, autoescape=True),
                    cast(DictDestination.aliases, String).contains(query.keyword, autoescape=True),
                )
            )
        total = await db.scalar(select(func.count()).select_from(DictDestination).where(*filters))
        rows = await db.scalars(
            select(DictDestination)
            .where(*filters)
            .order_by(DictDestination.sort_order, DictDestination.id)
            .offset((query.page - 1) * query.page_size)
            .limit(query.page_size)
        )
        return PageData[DestinationItemResponse](
            items=list(rows), total=total, page=query.page, page_size=query.page_size
        )

    @staticmethod
    async def create_destination(db, req, ctx) -> DictDestination:
        """校验父子层级并保存服务端计算的规范路径。"""
        parent = None
        if (req.level == "province") != (req.parent_id is None):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, "父节点与目的地层级不匹配")
        if req.parent_id is not None:
            # 与删除及父节点改名使用同一行锁，避免生成孤立节点或写入旧路径。
            parent = await _locked(db, DictDestination, req.parent_id)
            if parent.level != {"city": "province", "scenic": "city"}[req.level]:
                raise BusinessError(ErrorCode.VALIDATION_ERROR, "父节点与目的地层级不匹配")
        await _check_name(db, req.name, req.parent_id)
        node = DictDestination(
            **req.model_dump(exclude={"aliases"}),
            aliases=_aliases(req.name, req.aliases),
            path=f"{parent.path if parent else ''}/{req.name}",
        )
        db.add(node)
        await _flush_unique(db)
        await _audit(db, ctx, "dict_dest_create", node.id, {"path": node.path})
        await db.commit()
        return node

    @staticmethod
    async def update_destination(db, dest_id: int, req, ctx) -> DictDestination:
        """在同一事务级联后代及文档路径，提交后派发索引同步。"""
        node = await _locked(db, DictDestination, dest_id)
        old_path = node.path
        affected = []
        if node.name != req.name:
            await _check_name(db, req.name, node.parent_id, node.id)
            node.path = f"{old_path.rsplit('/', 1)[0]}/{req.name}"
            # 使用转义后的分隔符前缀，名称含 % 或 _ 时也只修改真实后代。
            descendants = await db.scalars(
                select(DictDestination)
                .where(DictDestination.path.startswith(f"{old_path}/", autoescape=True))
                .with_for_update()
            )
            for descendant in descendants:
                descendant.path = node.path + descendant.path[len(old_path) :]
            docs = await db.scalars(
                select(KbDocument)
                .where(
                    KbDocument.is_deleted == 0,
                    or_(
                        KbDocument.destination_path == old_path,
                        KbDocument.destination_path.startswith(f"{old_path}/", autoescape=True),
                    ),
                )
                .with_for_update()
            )
            for doc in docs:
                doc.destination_path = node.path + doc.destination_path[len(old_path) :]
                affected.append((doc.id, doc.current_version, doc.destination_path))
        node.name, node.sort_order, node.is_enabled = req.name, req.sort_order, req.is_enabled
        node.aliases = _aliases(req.name, req.aliases)
        await _flush_unique(db)
        await _audit(
            db, ctx, "dict_dest_update", node.id, {"old_path": old_path, "path": node.path}
        )
        await db.commit()
        await _publish_path_sync(affected, ctx.trace_id)
        return node

    @staticmethod
    async def delete_destination(db, dest_id: int, ctx) -> None:
        """仅删除无子节点且无未删除文档引用的目的地。"""
        node = await _locked(db, DictDestination, dest_id)
        if await db.scalar(
            select(DictDestination.id).where(DictDestination.parent_id == dest_id).limit(1)
        ):
            raise BusinessError(ErrorCode.DICT_IN_USE, "该目的地下存在子节点，请先删除子节点")
        if await db.scalar(
            select(KbDocument.id)
            .where(KbDocument.destination_id == dest_id, KbDocument.is_deleted == 0)
            .limit(1)
        ):
            raise BusinessError(ErrorCode.DICT_IN_USE, "该目的地已关联知识库文档，禁止删除")
        await db.delete(node)
        await _audit(db, ctx, "dict_dest_delete", dest_id, {"path": node.path})
        await db.commit()

    @staticmethod
    async def get_categories_with_tags(db, *, include_disabled: bool) -> list[dict]:
        """返回固定品类与按顺序分组的子标签。"""
        stmt = select(DictCategoryTag).order_by(DictCategoryTag.sort_order, DictCategoryTag.id)
        if not include_disabled:
            stmt = stmt.where(DictCategoryTag.is_enabled == 1)
        tags = {item["code"]: [] for item in FIXED_CATEGORIES}
        for tag in await db.scalars(stmt):
            tags[tag.category].append(tag)
        return [{**item, "tags": tags[item["code"]]} for item in FIXED_CATEGORIES]

    @staticmethod
    async def create_category_tag(db, req, ctx) -> DictCategoryTag:
        """新增品类标签，重复名称返回 40901。"""
        tag = DictCategoryTag(**req.model_dump())
        db.add(tag)
        await _flush_unique(db)
        await _audit(db, ctx, "dict_tag_create", tag.id, req.model_dump())
        await db.commit()
        return tag

    @staticmethod
    async def update_category_tag(db, tag_id: int, req, ctx) -> DictCategoryTag:
        """修改标签名称、排序与启停状态。"""
        tag = await _locked(db, DictCategoryTag, tag_id)
        for field, value in req.model_dump().items():
            setattr(tag, field, value)
        await _flush_unique(db)
        await _audit(db, ctx, "dict_tag_update", tag.id, req.model_dump())
        await db.commit()
        return tag

    @staticmethod
    async def delete_category_tag(db, tag_id: int, ctx) -> None:
        """物理删除标签字典项，文档历史标签由其自身 JSON 保留。"""
        tag = await _locked(db, DictCategoryTag, tag_id)
        await db.delete(tag)
        await _audit(db, ctx, "dict_tag_delete", tag.id, {"tag_name": tag.tag_name})
        await db.commit()

    @staticmethod
    async def get_destination_alias_map(db) -> dict[str, dict]:
        """按字典顺序返回启用节点名称与别名的归一化字典。"""
        rows = await db.scalars(
            select(DictDestination)
            .where(DictDestination.is_enabled == 1)
            .order_by(DictDestination.sort_order, DictDestination.id)
        )
        aliases = {}
        for row in rows:
            entity = {"id": row.id, "name": row.name, "level": row.level, "path": row.path}
            for name in [row.name, *(row.aliases or [])]:
                aliases.setdefault(name.lower(), entity)
        return aliases
