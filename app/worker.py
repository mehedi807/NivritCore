import asyncio
import fcntl
import logging
import os
import signal
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.core.database import make_engine
from app.features.operations import sandbox
from app.features.operations.models import Worker
from app.features.operations.service import healthy
from app.features.operations.storage import Storage
from app.workers import quotas
from app.workers.maintenance import register_worker, unregister_worker
from app.workers.recovery import recover
from app.workers.sandboxes import Pool
from app.workers.scheduler import schedule


async def main():
    settings = WorkerSettings()
    with (settings.work_root / "host-id").open() as identity:
        fcntl.flock(identity, fcntl.LOCK_EX | fcntl.LOCK_NB)
        host_id = UUID(identity.read().strip())
        for name in ("runtime", "workspaces"):
            (settings.work_root / name).mkdir(mode=0o700, exist_ok=True)
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopping.set)
        loop.set_default_executor(ThreadPoolExecutor(
            max_workers=(
                settings.per_worker_slots
                + settings.max_concurrent_file_operations
                + settings.max_concurrent_file_transfers
                + 3
            )
        ))
        sandbox.reconcile(settings, host_id)
        free = quotas.check(settings)
        tools = sandbox.versions(settings)
        engine = make_engine(settings)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        worker_id = uuid4()
        try:
            await recover(sessions, settings.worker_stale_seconds)
            await register_worker(sessions, worker_id, host_id, socket.gethostname(),
                                  settings.per_worker_slots, tools, free)
            try:
                await schedule(sessions, settings, Storage(settings), worker_id, Pool(settings, host_id), stopping)
            finally:
                await unregister_worker(sessions, worker_id)
        finally:
            await engine.dispose()


async def healthcheck() -> bool:
    settings = WorkerSettings()
    host_id = UUID((settings.work_root / "host-id").read_text().strip())
    runtimes = sandbox.docker("info", "--format", "{{json .Runtimes}}", timeout=3)
    if b'"runsc"' not in runtimes.stdout:
        return False
    with os.scandir(settings.work_root / "runtime"):
        pass
    fd = os.open(settings.work_root / "workspaces", os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        probe = quotas.control(fd, quotas.PROBE_PROJECT)
        if not (probe.blocks and probe.inodes):
            return False
    finally:
        os.close(fd)
    engine = make_engine(settings)
    try:
        async with async_sessionmaker(engine)() as session:
            return bool(await session.scalar(select(Worker.id).where(
                Worker.host_id == host_id, Worker.hostname == socket.gethostname(), healthy(settings),
            )))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if sys.argv[1:] == ["--health"]:
        sys.exit(0 if asyncio.run(healthcheck()) else 1)
    asyncio.run(main())
