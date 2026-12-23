import asyncio
import logging
import socket
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.features.conversations.models import Conversation
from app.features.operations.models import Operation, Sandbox, Worker
from app.features.operations.service import ACTIVE, lock_queue
from app.features.operations.storage import Storage
from app.workers.recovery import recover_operations

logger = logging.getLogger("nivritcore.worker")


async def register_worker(
    sessions: async_sessionmaker, worker_id: UUID, hostname: str, capacity: int, tools: dict
) -> None:
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        session.add(
            Worker(
                id=worker_id, hostname=hostname, started_at=now, heartbeat_at=now,
                capacity=capacity, tools=tools,
            )
        )


async def heartbeat(
    sessions: async_sessionmaker,
    worker_id: UUID,
    capacity: int = 1,
    tools: dict | None = None,
    hostname: str | None = None,
) -> None:
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        updated = await session.scalar(
            update(Worker)
            .where(Worker.id == worker_id)
            .values(heartbeat_at=now)
            .returning(Worker.id)
        )
        if updated is None:
            session.add(
                Worker(
                    id=worker_id, hostname=hostname or socket.gethostname(),
                    started_at=now, heartbeat_at=now,
                    capacity=capacity, tools=tools or {},
                )
            )


async def unregister_worker(sessions: async_sessionmaker, worker_id: UUID) -> None:
    async with sessions.begin() as session:
        await session.execute(delete(Worker).where(Worker.id == worker_id))


async def sweep_stale_workers(sessions: async_sessionmaker, stale_seconds: int) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_seconds)
    async with sessions() as discovery:
        stale_ids = (await discovery.scalars(
            select(Worker.id).where(Worker.heartbeat_at < cutoff)
        )).all()
    for worker_id in stale_ids:
        async with sessions.begin() as session:
            await lock_queue(session)
            now = datetime.now(UTC)
            stale = await session.scalar(
                select(Worker.id)
                .where(
                    Worker.id == worker_id,
                    Worker.heartbeat_at < now - timedelta(seconds=stale_seconds),
                )
                .with_for_update(skip_locked=True)
            )
            if stale is None:
                continue
            await recover_operations(session, Operation.worker_id == worker_id, now)
            await session.execute(delete(Worker).where(Worker.id == worker_id))


async def expire(sessions: async_sessionmaker, retention_days: int) -> None:
    async with sessions.begin() as session:
        await lock_queue(session)
        active = select(Operation.id).where(
            Operation.conversation_id == Conversation.id, Operation.status.in_(ACTIVE)
        ).exists()
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        conversations = await session.scalars(
            select(Conversation)
            .where(Conversation.state == "active", Conversation.last_used_at <= cutoff, ~active)
            .order_by(Conversation.last_used_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
        for conversation in conversations:
            conversation.state = "expired"
            session.add(Operation(conversation_id=conversation.id, kind="purge"))


async def begin_cleanup(
    sessions: async_sessionmaker, stale_seconds: int
) -> tuple[UUID, dict] | None:
    async with sessions.begin() as session:
        await lock_queue(session)
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=stale_seconds)
        pending = select(Operation.id).where(
            Operation.conversation_id == Conversation.id, Operation.status.in_(ACTIVE)
        ).exists()
        conversation = await session.scalar(
            select(Conversation)
            .where(
                Conversation.storage_dirty.is_(True), Conversation.state == "active",
                ~pending,
                ~select(Sandbox.conversation_id).where(Sandbox.conversation_id == Conversation.id).exists(),
                or_(Conversation.cleaning_at.is_(None), Conversation.cleaning_at <= cutoff),
            )
            .order_by(Conversation.last_used_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if conversation is None:
            return None
        conversation.cleaning_at = now
        return conversation.id, conversation.files


async def clean_objects(
    sessions: async_sessionmaker, storage: Storage, conversation_id: UUID, files: dict
) -> None:
    success = False
    try:
        await asyncio.to_thread(storage.prune, conversation_id, files)
    except Exception as exc:
        logger.warning("object_cleanup_failed type=%s", type(exc).__name__)
    else:
        success = True
    finally:
        async with sessions.begin() as session:
            values = {"cleaning_at": None}
            if success:
                values["storage_dirty"] = False
            await session.execute(
                update(Conversation).where(Conversation.id == conversation_id).values(**values)
            )
