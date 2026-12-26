import hashlib
import json
from datetime import UTC, datetime, timedelta
from logging import getLogger
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ServiceSettings
from app.features.conversations.models import Conversation, Workspace
from app.features.operations.models import Operation, Worker
from app.features.operations.waits import notify_operations

logger = getLogger(__name__)
ACTIVE = ("queued", "running")
QUEUE_LOCK = 541_376_893


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


async def lock_queue(session: AsyncSession) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(QUEUE_LOCK)))


def healthy(settings):
    return (Worker.capacity > 0) & (Worker.heartbeat_at > datetime.now(UTC) - timedelta(seconds=settings.worker_stale_seconds))


def unavailable():
    return ServiceError(503, "workspace_unavailable", "The assigned workspace is unavailable", 5)


async def require_host(session, settings, workspace):
    if workspace.state == "deleting":
        raise ServiceError(410, "workspace_deleted", "Workspace deleted")
    if not await session.scalar(select(Worker.id).where(
        Worker.host_id == workspace.host_id, healthy(settings),
    )):
        raise unavailable()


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


async def find_conversation(
    session: AsyncSession, application_id: str, conversation_id: UUID, *, lock: bool = False
) -> Conversation:
    query = select(Conversation).where(
        Conversation.id == conversation_id, Conversation.application_id == application_id
    )
    conversation = await session.scalar(query.with_for_update() if lock else query)
    if conversation is None:
        raise ServiceError(404, "conversation_not_found", "Conversation not found")
    return conversation


def require_active(conversation: Conversation, settings: ServiceSettings) -> None:
    if conversation.state != "active":
        raise ServiceError(410, "conversation_deleted", "Conversation deleted")


def busy(settings: ServiceSettings) -> ServiceError:
    logger.info("operation_admission status=busy duration_ms=0 peak_memory_bytes=0")
    return ServiceError(503, "busy", "The operation queue is at capacity", settings.retry_after_seconds)


async def submit(
    session: AsyncSession,
    settings: ServiceSettings,
    application_id: str,
    conversation_id: UUID,
    request_key: str | None,
    kind: str,
    payload: dict,
) -> Operation:
    digest = hashlib.sha256(
        json.dumps([kind, payload], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    await lock_queue(session)
    conversation = await find_conversation(session, application_id, conversation_id, lock=True)
    if kind != "usage":
        require_active(conversation, settings)
    if request_key is not None:
        existing = await session.scalar(
            select(Operation).where(
                Operation.conversation_id == conversation_id, Operation.request_key == request_key
            )
        )
        if existing is not None:
            if existing.request_hash != digest:
                raise ServiceError(409, "idempotency_conflict", "This key already identifies another request")
            return existing

    await require_host(session, settings, await session.get(Workspace, conversation.workspace_id))
    pending = await session.scalar(select(func.count()).select_from(Operation).where(
        Operation.status.in_(ACTIVE), Operation.conversation_id == conversation_id,
    ))
    if pending >= settings.max_queued_per_conversation + 1:
        raise busy(settings)
    if kind == "run" and not await session.scalar(select(Operation.id).where(
        Operation.status.in_(ACTIVE), Operation.conversation_id == conversation_id, Operation.kind == "run",
    ).limit(1)):
        admitted = await session.scalar(select(func.count(func.distinct(Operation.conversation_id))).where(
            Operation.status.in_(ACTIVE), Operation.kind == "run",
        ))
        if admitted >= settings.total_worker_slots:
            raise busy(settings)

    operation = Operation(
        conversation_id=conversation_id,
        kind=kind,
        request_key=request_key,
        request_hash=digest,
        payload=payload,
    )
    conversation.last_used_at = datetime.now(UTC)
    session.add(operation)
    await session.commit()
    return operation


async def get_operation(
    session: AsyncSession,
    settings: ServiceSettings,
    application_id: str,
    conversation_id: UUID,
    operation_id: UUID,
) -> Operation:
    # Read access and operation state from the same snapshot during concurrent deletion.
    row = (
        await session.execute(
            select(Conversation, Operation, Workspace.state)
            .join(Workspace, Workspace.id == Conversation.workspace_id)
            .outerjoin(
                Operation,
                (Operation.conversation_id == Conversation.id) & (Operation.id == operation_id),
            )
            .where(Conversation.id == conversation_id, Conversation.application_id == application_id)
        )
    ).one_or_none()
    if row is None:
        raise ServiceError(404, "conversation_not_found", "Conversation not found")
    conversation, operation, workspace_state = row
    if workspace_state == "deleting":
        raise ServiceError(410, "workspace_deleted", "Workspace deleted")
    if operation is None:
        require_active(conversation, settings)
        raise ServiceError(404, "operation_not_found", "Operation not found")
    if operation.kind not in ("purge", "usage"):
        require_active(conversation, settings)
    return operation


async def delete_conversation(
    session: AsyncSession, application_id: str, conversation_id: UUID
) -> Operation:
    await lock_queue(session)
    conversation = await find_conversation(session, application_id, conversation_id, lock=True)
    if conversation.state != "active":
        operation = await session.scalar(
            select(Operation).where(
                Operation.conversation_id == conversation_id, Operation.kind == "purge"
            )
        )
        if operation is not None:
            return operation
        raise ServiceError(410, "conversation_deleted", "Conversation deleted")
    conversation.state = "deleted"
    await revoke(session, [conversation_id], "conversation_deleted")
    operation = Operation(conversation_id=conversation_id, kind="purge")
    session.add(operation)
    await session.commit()
    return operation


async def revoke(session, ids, reason):
    failed = await session.scalars(
        update(Operation)
        .where(Operation.conversation_id.in_(ids), Operation.status == "queued")
        .values(status="failed", payload={}, result={"reason": reason}, finished_at=datetime.now(UTC))
        .returning(Operation.id)
    )
    running = await session.scalars(
        select(Operation.id).where(Operation.conversation_id.in_(ids), Operation.status == "running")
    )
    await notify_operations(session, [*failed, *running])
