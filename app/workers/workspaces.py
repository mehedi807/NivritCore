"""Trusted filesystem access. Only UUIDs below operator-owned roots become host paths."""

import logging
import os
import shutil
import stat
from contextlib import contextmanager
from uuid import UUID, uuid4

from app.core.config import WorkerSettings
from app.features.conversations.models import Workspace
from app.features.operations.schemas import validate_path
from app.workers import quotas

UID = 65532
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW


class FileError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@contextmanager
def directory(parent: int, parts, *, create=False, managed=False):
    fd = os.dup(parent)
    try:
        for name in parts:
            validate_path(name)
            if "/" in name:
                raise ValueError("Expected a single path component")
            created = False
            if create:
                try:
                    os.mkdir(name, 0o755, dir_fd=fd)
                    created = True
                except FileExistsError:
                    pass
            child = os.open(name, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if created and not managed:
                os.fchown(fd, UID, UID)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileError("invalid_path", "Expected a regular file")
        yield stream


def ensure_regular(parent, name, *, missing_ok=False):
    try:
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    if not stat.S_ISREG(mode):
        raise FileError("invalid_path", "Expected a regular file")


def replace(parent, name, source):
    ensure_regular(parent, name, missing_ok=True)
    temporary = f".write-{uuid4()}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as target:
            shutil.copyfileobj(source, target, length=262144)
            target.flush()
            os.fchown(fd, UID, UID)
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        raise


def listing(fd, prefix=""):
    for name in os.listdir(fd):
        try:
            path = validate_path(prefix + name)
        except ValueError:
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with directory(fd, [name]) as child:
                    yield from listing(child, path + "/")
            elif stat.S_ISREG(info.st_mode):
                yield {"path": path, "size": info.st_size}
        except (FileNotFoundError, NotADirectoryError):
            continue


def remove_tree(parent, name):
    # Linux shutil.rmtree uses descriptor-relative, symlink-resistant traversal.
    try:
        if stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=parent)
        else:
            os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass


class LocalWorkspace:
    def __init__(self, settings: WorkerSettings, workspace: Workspace):
        self.settings = settings
        self.workspace = workspace
        self.base = settings.work_root / "workspaces"
        self.path = self.base / str(workspace.id)

    @contextmanager
    def open(self, conversation: UUID | None):
        pending = self.workspace.state == "pending"
        if pending:
            self.path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.path, DIRECTORY)
        try:
            usage = quotas.assign(fd, self.workspace.project_id, self.settings.max_saved_bytes,
                                  self.settings.max_saved_files, create=pending)
            if pending:
                # Sticky root protects the root-owned conversation and skill namespaces.
                for name in ("conversations", ".skills", "projects", "shared"):
                    with directory(fd, [name], create=True, managed=name in ("conversations", ".skills")):
                        pass
                os.fchmod(fd, 0o1777)
                logging.info("workspace_allocated id=%s project=%d", self.workspace.id, self.workspace.project_id)
            if conversation is not None:
                with directory(fd, ["conversations"]) as parent:
                    with directory(parent, [str(conversation)], create=True):
                        pass
            yield fd, usage
        finally:
            os.close(fd)

    def purge(self, conversation: UUID | None):
        parent = os.open(self.base, DIRECTORY)
        try:
            if conversation is None:
                remove_tree(parent, str(self.workspace.id))
                quotas.clear(parent, self.workspace.project_id)
            else:
                try:
                    with directory(parent, [str(self.workspace.id), "conversations"]) as conversations:
                        remove_tree(conversations, str(conversation))
                except FileNotFoundError:
                    pass
        finally:
            os.close(parent)
