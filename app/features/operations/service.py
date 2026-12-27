import hashlib
import json
from datetime import UTC, datetime
from logging import getLogger
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ServiceSettings
from app.features.workspaces.models import Workspace, WorkspaceSession
from app.features.workspaces.service import (
    ServiceError, find_workspace, healthy, require_active, require_host, resolve_session,
    unavailable, workspace_filter,
)
from app.features.operations.models import Operation, Worker
from app.features.operations.waits import notify_operations

logger = getLogger(__name__)
ACTIVE = ("queued", "running")
QUEUE_LOCK = 541_376_893


async def lock_queue(session: AsyncSession) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(QUEUE_LOCK)))


async def runtime_versions(session: AsyncSession, settings: ServiceSettings) -> dict | None:
    workers = (await session.scalars(select(Worker).where(healthy(settings)))).all()
    if not workers:
        return None
    versions = {}
    for worker in workers:
        for name, version in worker.tools.items():
            if name not in versions or version < versions[name]:
                versions[name] = version
    return versions


def busy(settings: ServiceSettings) -> ServiceError:
    logger.info("operation_admission status=busy duration_ms=0 peak_memory_bytes=0")
    return ServiceError(503, "busy", "The operation queue is at capacity", settings.retry_after_seconds)


async def submit(
    session: AsyncSession,
    settings: ServiceSettings,
    application_id: str,
    workspace_id: str,
    session_id: str | None,
    request_key: str | None,
    kind: str,
    payload: dict,
) -> Operation:
    digest = hashlib.sha256(
        json.dumps([kind, payload], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    await lock_queue(session)
    if kind == "usage":
        workspace = await find_workspace(session, application_id, workspace_id)
        require_active(workspace)
        # Workspace-level requests reuse the queue of an existing session,
        # including after the last session has been deleted.
        item = await session.scalar(select(WorkspaceSession).where(
            WorkspaceSession.workspace_id == workspace.id
        ).order_by(WorkspaceSession.state, WorkspaceSession.last_used_at).limit(1))
    else:
        workspace, item = await resolve_session(
            session, application_id, workspace_id, session_id,
            create=settings if request_key is not None else None,
        )
        require_active(workspace, item)
    if request_key is not None:
        existing = await session.scalar(
            select(Operation).where(
                Operation.session_id == item.id, Operation.request_key == request_key
            )
        )
        if existing is not None:
            if existing.request_hash != digest:
                raise ServiceError(409, "idempotency_conflict", "This key already identifies another request")
            return existing

    await require_host(session, settings, workspace)
    pending = await session.scalar(select(func.count()).select_from(Operation).where(
        Operation.status.in_(ACTIVE), Operation.session_id == item.id,
    ))
    if pending >= settings.max_queued_per_session + 1:
        raise busy(settings)
    if kind == "run" and not await session.scalar(select(Operation.id).where(
        Operation.status.in_(ACTIVE), Operation.session_id == item.id, Operation.kind == "run",
    ).limit(1)):
        admitted = await session.scalar(select(func.count(func.distinct(Operation.session_id))).where(
            Operation.status.in_(ACTIVE), Operation.kind == "run",
        ))
        if admitted >= settings.total_worker_slots:
            raise busy(settings)

    operation = Operation(
        session_id=item.id,
        kind=kind,
        request_key=request_key,
        request_hash=digest,
        payload=payload,
    )
    item.last_used_at = datetime.now(UTC)
    session.add(operation)
    await session.commit()
    return operation


async def get_operation(
    session: AsyncSession, application_id: str, workspace_id: str,
    session_id: str | None, operation_id: UUID,
) -> Operation:
    # Resolve both gateway keys and read the operation in the same snapshot.
    query = (
        select(Workspace, WorkspaceSession, Operation)
        .select_from(Workspace).join(WorkspaceSession)
        .outerjoin(Operation, (Operation.session_id == WorkspaceSession.id) & (Operation.id == operation_id))
        .where(workspace_filter(application_id, workspace_id))
    )
    if session_id is None:
        query = query.where(Operation.kind == "usage")
    else:
        query = query.where(WorkspaceSession.external_id == session_id)
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise ServiceError(404, "session_not_found", "Session not found")
    workspace, item, operation = row
    monitor_cleanup = operation is not None and operation.kind in ("purge", "usage")
    require_active(workspace, None if monitor_cleanup else item)
    if operation is None:
        raise ServiceError(404, "operation_not_found", "Operation not found")
    return operation


async def delete_session(
    session: AsyncSession, application_id: str, workspace_id: str, session_id: str,
) -> Operation:
    await lock_queue(session)
    workspace, item = await resolve_session(session, application_id, workspace_id, session_id)
    if item.state != "active":
        operation = await session.scalar(
            select(Operation).where(Operation.session_id == item.id, Operation.kind == "purge")
        )
        if operation is not None:
            return operation
        require_active(workspace, item)
    item.state = "deleted"
    await revoke(session, [item.id], "session_deleted")
    operation = Operation(session_id=item.id, kind="purge")
    session.add(operation)
    await session.commit()
    return operation


async def delete_workspace(session: AsyncSession, application_id: str, workspace_id: str):
    await lock_queue(session)
    workspace = await find_workspace(session, application_id, workspace_id)
    if workspace.state == "deleting":
        return
    workspace.state = "deleting"
    ids = list(await session.scalars(
        update(WorkspaceSession).where(WorkspaceSession.workspace_id == workspace.id)
        .values(state="deleted").returning(WorkspaceSession.id)
    ))
    await revoke(session, ids, "workspace_deleted")
    # A workspace and its first session are created in one transaction.
    session.add(Operation(session_id=ids[0], kind="purge_workspace"))
    await session.commit()


async def revoke(session, ids, reason):
    failed = await session.scalars(
        update(Operation)
        .where(Operation.session_id.in_(ids), Operation.status == "queued")
        .values(status="failed", payload={}, result={"reason": reason}, finished_at=datetime.now(UTC))
        .returning(Operation.id)
    )
    running = await session.scalars(
        select(Operation.id).where(Operation.session_id.in_(ids), Operation.status == "running")
    )
    await notify_operations(session, [*failed, *running])
