import asyncio
import logging
import shutil
import signal
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import ServiceSettings, WorkerSettings
from app.core.database import make_engine
from app.features.operations import sandbox
from app.features.operations.models import Worker
from app.features.operations.storage import Storage
from app.workers.executor import finish, handle, process_job
from app.workers.maintenance import (
    begin_cleanup,
    clean_objects,
    expire,
    heartbeat,
    register_worker,
    sweep_stale_workers,
    unregister_worker,
)
from app.workers.recovery import recover
from app.workers.sandboxes import prune_dead, reconcile as reconcile_sandboxes
from app.workers.scheduler import claim, schedule

logger = logging.getLogger("nivritcore.worker")


async def main():
    settings = WorkerSettings()
    settings.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=settings.per_worker_slots + 2))
    engine = make_engine(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    storage = Storage(settings)
    worker_id = uuid4()
    hostname = socket.gethostname()
    registered = False
    current = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, current.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        for path in settings.work_root.glob("job-*"):
            if path.is_dir() and not path.is_symlink():
                await asyncio.to_thread(shutil.rmtree, path)
        try:
            await asyncio.to_thread(storage.check)
        except (BotoCoreError, ClientError):
            raise RuntimeError("Object storage readiness check failed") from None
        tools = await asyncio.to_thread(sandbox.versions, settings)
        await recover(sessions, settings.worker_stale_seconds)
        await register_worker(
            sessions, worker_id, hostname, settings.per_worker_slots, tools
        )
        registered = True
        await prune_dead(sessions, settings)
        await reconcile_sandboxes(sessions, settings, worker_id)
        await schedule(sessions, settings, storage, worker_id, tools)
    except asyncio.CancelledError:
        pass
    finally:
        if registered:
            await unregister_worker(sessions, worker_id)
        await engine.dispose()


async def healthcheck() -> bool:
    settings = ServiceSettings()
    engine = make_engine(settings)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as session:
            cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_stale_seconds)
            worker_id = await session.scalar(
                select(Worker.id)
                .where(Worker.hostname == socket.gethostname(), Worker.heartbeat_at > cutoff)
                .limit(1)
            )
            return worker_id is not None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if sys.argv[1:] == ["--health"]:
        sys.exit(0 if asyncio.run(healthcheck()) else 1)
    asyncio.run(main())
