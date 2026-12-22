"""M03 知识库维护服务，导出任务报告存取、校验与逐文档执行入口。"""

import asyncio

from loguru import logger
from sqlalchemy import select

from app.core.exceptions import BusinessError, ErrorCode
from app.core.security import RequestContext
from app.db.mysql import get_session_factory
from app.db.redis import get_redis
from app.ingestion.cleanup import delete_document_assets
from app.ingestion.maintenance import inspect_document, inspect_history, rebuild_index
from app.models.document import KbDocument
from app.models.user import SysAuditLog, SysUser
from app.providers import EmbeddingModel
from app.schemas.maintenance import Item, MaintenanceRequest, Operation, Report, Target
from app.services.audit_service import AuditService
from app.services.document_service import DocumentService

_TTL = 7 * 86400
_PREFIX = "tk:maintenance:"


async def save_report(report: Report, *, initial: bool = False) -> None:
    """写入任务快照，只有创建任务时移动最近任务指针，防止旧任务覆盖新任务。"""
    async with get_redis().pipeline(transaction=True) as pipe:
        pipe.setex(f"{_PREFIX}job:{report.job_id}", _TTL, report.model_dump_json())
        if initial:
            pipe.setex(f"{_PREFIX}latest:{report.operation}", _TTL, report.job_id)
        await pipe.execute()


async def read_report(operation: Operation, job_id: str | None = None) -> Report | None:
    """按操作类型查询当前或指定任务，过期或类型不符时返回空。"""
    redis = get_redis()
    job_id = job_id or await redis.get(f"{_PREFIX}latest:{operation}")
    raw = await redis.get(f"{_PREFIX}job:{job_id}") if job_id else None
    report = Report.model_validate_json(raw) if raw else None
    return report if report and report.operation == operation else None


async def submit(operation: Operation, body: MaintenanceRequest, ctx: RequestContext) -> Report:
    """先校验选择范围、提交操作审计，再派发维护任务，派发失败记录可见状态。"""
    from app.tasks.maintenance_tasks import dispatch

    body.validate_operation(operation)
    report = Report(operation=operation, total=len(body.targets))
    async with get_session_factory().begin() as db:
        await AuditService.record(
            db,
            user_id=ctx.user_id,
            action=f"kb_{operation}",
            target_type="maintenance",
            target_id=report.job_id,
            trace_id=ctx.trace_id,
            ip=ctx.ip,
            detail={"targets": body.model_dump()["targets"]},
        )
    await save_report(report, initial=True)
    try:
        await dispatch(operation, report.job_id, body, ctx)
    except Exception:  # noqa: BLE001 - 派发边界隐藏连接与认证信息
        report.status = "failed"
        report.issues.append("派发未确认，请核对任务队列")
        await save_report(report)
        raise BusinessError(ErrorCode.INTERNAL_ERROR, report.issues[0]) from None
    return report


async def _cleanup(item: Item, user_id: int, ip: str | None, trace_id: str, job_id: str) -> None:
    """按版本提交一份软删除，只有本任务自己的删除记录可用于重试物理清理。"""
    async with get_session_factory()() as db:
        doc = await db.get(KbDocument, item.doc_id)
        if not doc or doc.current_version != item.version:
            raise BusinessError(ErrorCode.CONFLICT, "文档不存在或版本已变更")
        item.title = doc.title
        if doc.is_deleted:
            # 只允许恢复同一批次已经提交、尚未完成清理的资产，禁止借 ID 清理历史删除。
            own_delete = await db.scalar(
                select(SysAuditLog.detail)
                .where(
                    SysAuditLog.trace_id == trace_id,
                    SysAuditLog.action == "doc_delete",
                    SysAuditLog.user_id == user_id,
                    SysAuditLog.target_type == "document",
                    SysAuditLog.target_id == str(item.doc_id),
                )
                .limit(1)
            )
            if not own_delete or own_delete.get("job_id") != job_id:
                raise BusinessError(ErrorCode.CONFLICT, "文档已由其他操作删除")
        else:
            await DocumentService(db).mark_deleted(
                item.doc_id, user_id, ip, trace_id, expected_version=item.version, job_id=job_id
            )
    # 已在维护队列执行，直接等待清理完成，再将本行标为成功。
    if not await delete_document_assets(item.doc_id):
        raise RuntimeError("未确认资产清理")


async def _check_admin(user_id: int) -> None:
    """排队后再次核对账号，防止角色被撤销后仍能执行批量修改。"""
    async with get_session_factory()() as db:
        actor = await db.get(SysUser, user_id)
        if not actor or not actor.status or actor.role != "admin":
            raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "管理员权限已失效")


async def _process(
    operation: Operation,
    job_id: str,
    target: Target,
    user_id: int | None,
    ip: str | None,
    trace_id: str,
    embedding: EmbeddingModel | None,
) -> Item:
    """逐文档执行，瞬时失败退避三次，拒绝范围或版本变化时直接跳过。"""
    for attempt in range(4):
        item = Item(**target.model_dump())
        try:
            if operation == "inspect":
                await inspect_document(item)
            else:
                if user_id is None:
                    raise BusinessError(ErrorCode.ROLE_FORBIDDEN, "缺少管理员身份")
                await _check_admin(user_id)
                if operation == "cleanup":
                    await _cleanup(item, user_id, ip, trace_id, job_id)
                elif operation == "rebuild" and embedding is not None:
                    await rebuild_index(item, embedding)
                else:
                    raise RuntimeError("维护操作未正确配置")
            return item
        except Exception as exc:  # noqa: BLE001 - 单份文档失败不阻塞其余文档
            if isinstance(exc, BusinessError) and exc.code in (
                ErrorCode.NOT_FOUND,
                ErrorCode.CONFLICT,
                ErrorCode.ROLE_FORBIDDEN,
            ):
                item.status = "skipped"
                item.issues.append(str(exc))
                return item
            logger.bind(doc_id=item.doc_id, error_type=type(exc).__name__, attempt=attempt).warning(
                "知识库维护单项未完成"
            )
            if attempt == 3:
                item.status = "failed"
                reason = (
                    "清理未完成，请核对软删除与剩余资产" if operation == "cleanup" else "执行失败"
                )
                item.issues.append(f"{reason}（{type(exc).__name__}）")
                return item
            await asyncio.sleep(2**attempt)
    raise RuntimeError("维护任务重试结束")


async def execute(
    operation: Operation,
    job_id: str | None,
    body: MaintenanceRequest,
    user_id: int | None,
    ip: str | None,
    trace_id: str,
    embedding: EmbeddingModel | None,
) -> None:
    """执行手动或定时任务，恢复时跳过已完成项。巡检只读取五库，不改动会话快照。"""
    body.validate_operation(operation)
    if not job_id:
        raise ValueError("缺少维护任务 ID")
    report = await read_report(operation, job_id)
    if not report or report.status in ("completed", "failed"):
        return
    report.status = "running"
    targets = body.targets
    if operation == "inspect":
        async with get_session_factory()() as db:
            rows = await db.execute(
                select(KbDocument.id, KbDocument.current_version)
                .where(KbDocument.is_deleted == 0, KbDocument.parse_status == "ready")
                .order_by(KbDocument.id)
            )
            targets = [Target(doc_id=d, version=v) for d, v in rows]
    report.total = len(targets)
    await save_report(report)
    done = {(i.doc_id, i.version) for i in report.items}
    for target in targets:
        if (target.doc_id, target.version) in done:
            continue
        item = await _process(operation, job_id, target, user_id, ip, trace_id, embedding)
        report.items.append(item)
        if operation != "inspect" or len(report.items) % 25 == 0:
            await save_report(report)
    if operation == "inspect":
        try:
            missing = await inspect_history()
            if missing:
                report.issues.append(f"MongoDB 有 {missing} 组来源找不到对应 MySQL 版本")
        except Exception as exc:  # noqa: BLE001 - 历史检查失败仍保留各文档报告
            report.issues.append(f"MongoDB 历史引用无法核验（{type(exc).__name__}）")
    report.status = "completed"
    await save_report(report)
