import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update

from app.features.conversations.models import Conversation, Workspace
from app.features.operations.models import Operation, Worker
from app.features.operations.service import lock_queue
from app.features.operations.storage import export_key
from app.workers.recovery import recover_operations


async def register_worker(sessions, worker_id, host_id, hostname, capacity, tools, free_bytes):
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        await lock_queue(session)
        # The exclusive local lock and Docker reconciliation precede registration.
        previous = await session.scalar(delete(Worker).where(Worker.host_id == host_id).returning(Worker.id))
        if previous:
            await recover_operations(session, Operation.worker_id == previous, now)
        session.add(Worker(id=worker_id, host_id=host_id, hostname=hostname, started_at=now,
                           heartbeat_at=now, capacity=capacity, tools=tools, free_bytes=free_bytes))


async def heartbeat(sessions, worker_id, free_bytes, draining=False):
    async with sessions.begin() as session:
        values = dict(heartbeat_at=datetime.now(UTC), free_bytes=free_bytes)
        if draining:
            values["capacity"] = 0
        updated = await session.scalar(
            update(Worker).where(Worker.id == worker_id).values(**values).returning(Worker.id)
        )
        if updated is None:
            raise RuntimeError("Worker registration lost")


async def unregister_worker(sessions, worker_id):
    async with sessions.begin() as session:
        await lock_queue(session)
        await recover_operations(session, Operation.worker_id == worker_id)
        await session.execute(delete(Worker).where(Worker.id == worker_id))


async def sweep_stale_workers(sessions, stale_seconds):
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_seconds)
    async with sessions.begin() as session:
        await lock_queue(session)
        stale = list(await session.scalars(
            delete(Worker).where(Worker.heartbeat_at < cutoff).returning(Worker.id)
        ))
        if stale:
            await recover_operations(session, Operation.worker_id.in_(stale))


async def expire(sessions, settings, storage, host_id):
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        old = select(Operation.id).where(
            or_(Operation.finished_at < now - timedelta(days=settings.retention_days),
                and_(Operation.request_key.is_(None), Operation.kind.in_(("usage", "list", "stat")),
                     Operation.finished_at < now - timedelta(minutes=1))),
            Operation.export_until.is_(None),
        ).limit(500)
        await session.execute(delete(Operation).where(Operation.id.in_(old)))
        exports = (await session.execute(
            select(Operation.id, Operation.conversation_id).join(Conversation).join(Workspace)
            .where(Workspace.host_id == host_id, Operation.finished_at.is_not(None),
                   Operation.export_until <= now).order_by(Operation.export_until).limit(100)
        )).all()
    for op_id, conversation_id in exports:
        try:
            await asyncio.to_thread(storage.remove, export_key(conversation_id, op_id))
        except Exception as exc:
            logging.warning("export_expiry_failed type=%s", type(exc).__name__)
            break
        async with sessions.begin() as session:
            await session.execute(update(Operation).where(Operation.id == op_id).values(export_until=None))
