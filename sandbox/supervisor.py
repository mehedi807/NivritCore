"""Keep one isolated container alive and run its queued jobs."""

import json
import os
import re
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from uuid import UUID

UID = 65532
WORKSPACE = Path("/workspace")
INPUT = Path("/nivrit-input")
OUTPUT = Path("/nivrit-output")
TMP = Path("/tmp")
READY = OUTPUT / "ready"
SHUTDOWN = OUTPUT / "shutdown"
POLL_SECONDS = 0.1
COMMANDS = {
    "python": ["/usr/local/bin/python", "-"],
    "node": ["/usr/local/bin/node", "--input-type=module", "-"],
    "shell": ["/bin/bash", "-s"],
}
STOP = False


def tool_versions() -> dict:
    commands = {
        "python": ["python", "--version"],
        "node": ["node", "--version"],
        "bash": ["bash", "--version"],
        "ffmpeg": ["ffmpeg", "-version"],
        "pango": ["pango-view", "--version"],
        "poppler": ["pdftotext", "-v"],
        "libreoffice": ["libreoffice", "--version"],
    }
    tools = {}
    for name, command in commands.items():
        value = subprocess.check_output(command, stderr=subprocess.STDOUT, timeout=10)
        tools[name] = value.decode(errors="replace").splitlines()[0]
    for package in ("openpyxl", "Pillow", "pypdf", "python-docx", "python-pptx"):
        tools[package] = version(package)
    return tools


def child_identity() -> dict:
    if os.geteuid() == 0:
        return {"user": UID, "group": UID, "extra_groups": []}
    return {}


def capture(pipe, limit: int, result: dict, key: str) -> None:
    saved = bytearray()
    truncated = False
    with pipe:
        while chunk := pipe.read1(65_536):
            remaining = limit - len(saved)
            saved.extend(chunk[:remaining])
            truncated |= len(chunk) > remaining
    result[key] = saved.decode("utf-8", "replace").replace("\x00", "\ufffd")
    result[key + "_truncated"] = truncated


def wait_child(process: subprocess.Popen, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        try:
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
        except ChildProcessError:
            process.wait()
            return None
        if pid == process.pid:
            process.returncode = os.waitstatus_to_exitcode(status)
            return usage
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(0.01, remaining))


def reap_child(process: subprocess.Popen):
    if process.returncode is not None:
        return None
    try:
        pid, status, usage = os.wait4(process.pid, 0)
    except ChildProcessError:
        process.wait()
        return None
    process.returncode = os.waitstatus_to_exitcode(status)
    return usage


def uid_pids() -> list[int]:
    pids = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            status = Path(entry.path, "status").read_text()
        except OSError:
            continue
        for line in status.splitlines():
            if line.startswith("Uid:"):
                if int(line.split()[1]) == UID:
                    pids.append(int(entry.name))
                break
    return pids


def descendant_pids() -> list[int]:
    children = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            status = Path(entry.path, "status").read_text()
        except OSError:
            continue
        parent = None
        for line in status.splitlines():
            if line.startswith("PPid:"):
                parent = int(line.split()[1])
                break
        if parent is not None:
            children.setdefault(parent, []).append(int(entry.name))
    found = []
    pending = list(children.get(os.getpid(), []))
    while pending:
        pid = pending.pop()
        if pid == os.getpid():
            continue
        found.append(pid)
        pending.extend(children.get(pid, []))
    return found


def tracked_pids() -> list[int]:
    if os.getpid() == 1 or UID != os.getuid():
        return uid_pids()
    return descendant_pids()


def kill_children(group: int | None = None) -> None:
    if group is not None:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for pid in tracked_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def reap_children() -> None:
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            break


def execute(spec: dict, code: bytes) -> dict:
    def child_limits():
        size = spec["max_file_bytes"]
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(TMP),
        "TMPDIR": str(TMP),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    if "PLAYWRIGHT_BROWSERS_PATH" in os.environ:
        environment["PLAYWRIGHT_BROWSERS_PATH"] = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    result = {"reason": None}
    with tempfile.TemporaryFile(dir=TMP) as source:
        source.write(code)
        source.seek(0)
        started = time.monotonic()
        result["code_started_at"] = datetime.now(UTC).isoformat()
        process = subprocess.Popen(
            COMMANDS[spec["language"]], stdin=source, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=environment, start_new_session=True,
            cwd=WORKSPACE / "conversations" / str(UUID(spec["conversation_id"])),
            preexec_fn=child_limits, **child_identity(),
        )
        readers = [
            threading.Thread(target=capture, args=(pipe, spec["max_output_bytes"], result, key))
            for pipe, key in ((process.stdout, "stdout"), (process.stderr, "stderr"))
        ]
        for reader in readers:
            reader.start()
        usage = None
        try:
            usage = wait_child(process, spec["timeout_seconds"])
            if process.returncode == -signal.SIGXFSZ:
                result["reason"] = "size_limit"
            elif process.returncode:
                result["reason"] = "code_error"
        except subprocess.TimeoutExpired:
            result["reason"] = "time_limit"
        finally:
            kill_children(process.pid)
            if usage is None:
                usage = reap_child(process)
            for reader in readers:
                reader.join()
            for _ in range(10):
                kill_children()
                reap_children()
                if not tracked_pids():
                    break
                time.sleep(0.01)
    result["exit_code"] = process.returncode
    if result["reason"] == "code_error":
        error = result["stderr"].strip()
        if error.endswith("MemoryError") or "JavaScript heap out of memory" in error:
            result["reason"] = "memory_limit"
    result["duration_ms"] = round((time.monotonic() - started) * 1000)
    peak_kib = usage.ru_maxrss if usage is not None else 0
    result["peak_memory_bytes"] = peak_kib * 1024 if peak_kib else None
    return result


def write_outcome(operation_id: str, result: dict) -> None:
    draft = OUTPUT / f"outcome-{operation_id}.tmp"
    draft.write_text(json.dumps(result))
    draft.replace(OUTPUT / f"outcome-{operation_id}.json")


def pending_jobs() -> list[Path]:
    jobs = []
    for path in INPUT.glob("job-*.json"):
        try:
            if (OUTPUT / f"outcome-{path.stem[4:]}.json").exists():
                continue
            jobs.append((path.stat().st_mtime, path.name, path))
        except OSError:
            continue
    return [path for _, _, path in sorted(jobs)]


def handle_signal(signum, frame) -> None:
    global STOP
    STOP = True


def main() -> None:
    global STOP
    if sys.argv[1:] == ["--tools"]:
        print(json.dumps(tool_versions()))
        return
    if os.getpid() != 1:
        raise RuntimeError("The supervisor must be PID 1 of the sandbox")
    READY.unlink(missing_ok=True)
    SHUTDOWN.unlink(missing_ok=True)
    os.chmod(TMP, 0o1777)
    READY.write_text(str(os.getpid()))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handle_signal)
    while not STOP:
        if SHUTDOWN.exists():
            break
        jobs = pending_jobs()
        if jobs:
            for path in jobs:
                try:
                    spec = json.loads(path.read_text())
                    operation_id = str(spec["operation_id"])
                    if not re.fullmatch(r"[0-9a-fA-F-]{36}", operation_id):
                        raise ValueError("invalid operation ID")
                except (OSError, ValueError, KeyError, TypeError):
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
                try:
                    result = execute(spec, spec["code"].encode("utf-8"))
                except Exception:
                    result = {"reason": "internal_error", "message": "The sandbox could not finish the job"}
                kill_children()
                reap_children()
                write_outcome(operation_id, result)
                if STOP or SHUTDOWN.exists():
                    break
            continue
        time.sleep(POLL_SECONDS)
    kill_children()
    reap_children()
    READY.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
