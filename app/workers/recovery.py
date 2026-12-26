from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.features.operations.jobs import PURGES
from app.features.operations.models import Operation, Worker
from app.features.operations.service import lock_queue
from app.features.operations.waits import notify_operations

INTERRUPTED = {
    "reason": "interrupted",
    "message": "The worker stopped before the result was saved",
}


async def recover_operations(
    session: AsyncSession, condition, now: datetime | None = None
) -> None:
    now = now or datetime.now(UTC)
    failed = await session.scalars(
        update(Operation)
        .where(Operation.status == "running", Operation.kind.not_in(PURGES), condition)
        .values(
            status="failed", payload={}, result=dict(INTERRUPTED),
            finished_at=now, worker_id=None,
        )
        .returning(Operation.id)
    )
    await session.execute(
        update(Operation)
        .where(Operation.status == "running", Operation.kind.in_(PURGES), condition)
        .values(
            status="queued", started_at=None, worker_id=None,
            available_at=now + timedelta(seconds=30),
        )
    )
    await notify_operations(session, failed)


async def recover(sessions: async_sessionmaker, stale_seconds: int = 60) -> None:
    async with sessions.begin() as session:
        await lock_queue(session)
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_seconds)
        live = select(Worker.id).where(Worker.heartbeat_at > cutoff)
        await recover_operations(
            session, or_(Operation.worker_id.is_(None), Operation.worker_id.not_in(live))
        )
