"""Linux project quotas for the dedicated ext4 workspace filesystem."""

import ctypes
import errno
import fcntl
import logging
import os
from array import array
from contextlib import contextmanager

from app.core.config import WorkerSettings

# Linux UAPI: asm/unistd.h (amd64 and arm64), linux/quota.h and linux/fs.h.
QUOTACTL_FD = 443
PRJQUOTA = 2
Q_GETQUOTA = 0x800007
Q_SETQUOTA = 0x800008
QIF_LIMITS = 1 | 4
FS_IOC_FSGETXATTR = 0x801C581F
FS_IOC_FSSETXATTR = 0x401C5820
PROJINHERIT = 0x200
PROBE_PROJECT = 9999
libc = ctypes.CDLL(None, use_errno=True)


class Quota(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "blocks", "soft_blocks", "bytes_used", "inodes", "soft_inodes",
        "inodes_used", "block_time", "inode_time",
    )] + [("valid", ctypes.c_uint32)]


def control(fd: int, project: int, limits: Quota | None = None) -> Quota:
    command = Q_GETQUOTA if limits is None else Q_SETQUOTA
    data = Quota() if limits is None else limits
    if libc.syscall(QUOTACTL_FD, fd, (command << 8) | PRJQUOTA, project, ctypes.byref(data)) < 0:
        error = ctypes.get_errno()
        logging.error("quota_failure project=%d errno=%d", project, error)
        raise OSError(error, os.strerror(error))
    return data


def assign(fd: int, project: int, size: int, inodes: int, *, create: bool) -> dict:
    attrs = array("I", [0] * 7)
    fcntl.ioctl(fd, FS_IOC_FSGETXATTR, attrs)
    if create and attrs[3] == 0:
        attrs[0] |= PROJINHERIT
        attrs[3] = project
        fcntl.ioctl(fd, FS_IOC_FSSETXATTR, attrs)
        fcntl.ioctl(fd, FS_IOC_FSGETXATTR, attrs)
    if attrs[3] != project or not attrs[0] & PROJINHERIT:
        raise OSError("Workspace project inheritance is missing")
    blocks = size // 1024
    if not blocks or not inodes:
        raise ValueError("A workspace must have nonzero block and inode limits")
    data = control(fd, project)
    if (data.blocks, data.inodes) != (blocks, inodes):
        control(fd, project, Quota(blocks=blocks, inodes=inodes, valid=QIF_LIMITS))
        data = control(fd, project)
        if (data.blocks, data.inodes) != (blocks, inodes):
            raise OSError("Project hard limits were not applied")
    return dict(bytes_used=data.bytes_used, inodes_used=data.inodes_used,
                bytes_limit=data.blocks * 1024, inodes_limit=data.inodes)


def clear(fd: int, project: int) -> None:
    control(fd, project, Quota(valid=QIF_LIMITS))


@contextmanager
def probe_directory(folder):
    # A killed startup can leave probe inodes charged to this reserved project.
    probe = folder / ".quota-probe"
    probe.mkdir(mode=0o700, exist_ok=True)
    for name in ("blocks", "inodes"):
        (probe / name).unlink(missing_ok=True)
    try:
        yield probe
    finally:
        for name in ("blocks", "inodes"):
            (probe / name).unlink(missing_ok=True)
        probe.rmdir()


def check(settings: WorkerSettings) -> int:
    folder = settings.work_root / "workspaces"
    stats = os.statvfs(folder)
    # Test kernel enforcement on a reserved disposable project. Accounting alone
    # is insufficient. Neither probe may succeed even as the worker's uid.
    with probe_directory(folder) as probe:
        fd = os.open(probe, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            assign(fd, PROBE_PROJECT, stats.f_frsize * 2, 2, create=True)
            with (probe / "blocks").open("xb", buffering=0) as file:
                try:
                    os.posix_fallocate(file.fileno(), 0, stats.f_frsize * 4)
                except OSError as exc:
                    if exc.errno != errno.EDQUOT:
                        raise
                else:
                    raise OSError("Project block quota is not enforced")
            try:
                (probe / "inodes").touch(exist_ok=False)
            except OSError as exc:
                if exc.errno != errno.EDQUOT:
                    raise
            else:
                raise OSError("Project inode quota is not enforced")
        finally:
            os.close(fd)
    return stats.f_bavail * stats.f_frsize
