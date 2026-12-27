"""A worker owns the warm containers on its host for its process lifetime."""

import threading
import time
from collections import OrderedDict
from uuid import UUID

from app.core.config import WorkerSettings
from app.features.operations import jobs, sandbox


class Pool:
    def __init__(self, settings: WorkerSettings, host_id: UUID):
        self.settings = settings
        self.host_id = host_id
        self.lock = threading.Lock()
        self.removal_lock = threading.Lock()
        self.busy = set()
        self.idle = OrderedDict()
        self.retiring = {}

    def retire(self, workspace_id, container):
        with self.lock:
            self.retiring[container] = workspace_id
        self.remove(container)

    def remove(self, container):
        # The idle timer, eviction and explicit deletion may select the same container.
        with self.removal_lock:
            with self.lock:
                if container not in self.retiring:
                    return
            sandbox.stop(container)
            with self.lock:
                del self.retiring[container]

    def run(self, workspace, operation):
        key = workspace.workspace.id
        with self.lock:
            primary = key not in self.busy
            self.busy.add(key)
            container, _ = self.idle.pop(key, (None, None))
        keep = False
        try:
            if container and not sandbox.is_running(container.name):
                self.retire(key, container)
                container = None
            if container is None:
                container = sandbox.create(self.host_id, operation.id, workspace.path, self.settings)
            result = sandbox.submit(container, operation.id, jobs.run_spec(self.settings, operation),
                                    self.settings.max_run_seconds + 25)
            keep = primary and result["reason"] in (None, "code_error", "size_limit")
            return result
        finally:
            with self.lock:
                if primary:
                    self.busy.remove(key)
                if keep:
                    self.idle[key] = (container, time.monotonic())
                    container = None
                    if len(self.idle) > self.settings.max_idle_containers_per_worker:
                        key, (container, _) = self.idle.popitem(last=False)
                if container:
                    self.retiring[container] = key
            if container:
                self.remove(container)

    def cleanup(self, *, workspace_id=None, drain=False):
        cutoff = time.monotonic() - self.settings.sandbox_idle_seconds
        with self.lock:
            expired = [(key, container) for key, (container, last) in self.idle.items()
                       if drain or key == workspace_id or (workspace_id is None and last <= cutoff)]
            for key, container in expired:
                self.idle.pop(key)
                self.retiring[container] = key
            pending = [container for container, key in self.retiring.items()
                       if workspace_id is None or workspace_id == key]
        for container in pending:
            self.remove(container)
