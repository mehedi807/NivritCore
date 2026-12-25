"""Keep one isolated container alive and run its queued jobs."""

import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from filecmp import cmp as same_contents
from importlib.metadata import version
from pathlib import Path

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


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def clear_workspace() -> None:
    for item in WORKSPACE.iterdir():
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        else:
            shutil.rmtree(item)


def own_and_mode(path: Path, mode: int) -> None:
    if os.geteuid() == 0:
        os.chown(path, 0, 0)
        os.chmod(path, mode)
        os.chown(path, UID, UID)
    else:
        os.chmod(path, mode)
        os.chown(path, UID, UID)


def normalize(root: Path) -> None:
    own_and_mode(root, 0o750)
    for folder, directories, files in os.walk(root, topdown=False):
        path = Path(folder)
        for name in files:
            item = path / name
            if not stat.S_ISREG(item.lstat().st_mode):
                item.unlink()
            else:
                own_and_mode(item, 0o640)
        for name in directories:
            item = path / name
            if item.is_symlink():
                item.unlink()
                continue
            own_and_mode(item, 0o750)
            try:
                item.rmdir()
            except OSError:
                pass
    os.chmod(TMP, 0o1777)


def restore(source: Path) -> None:
    if os.geteuid() == 0:
        os.chown(WORKSPACE, 0, 0)
    clear_workspace()
    if source.is_dir():
        shutil.copytree(source, WORKSPACE, dirs_exist_ok=True)
    normalize(WORKSPACE)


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
            stderr=subprocess.PIPE, cwd=WORKSPACE, env=environment, start_new_session=True,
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


class FolderLimit(Exception):
    pass


def valid_relative(relative: str) -> bool:
    parts = relative.split("/")
    return (
        bool(relative)
        and len(relative.encode()) <= 1024
        and all(
            part and part not in {".", ".."} and len(part.encode()) <= 255
            for part in parts
        )
        and not any(
            ord(char) < 32 or ord(char) == 127 or char == "\\" for char in relative
        )
        and not relative.startswith("/")
    )


def snapshot(spec: dict, destination: Path) -> None:
    size = 0
    files = 0
    directories = 0

    def copy_folder(source: Path, target: Path, depth: int, prefix: str) -> None:
        nonlocal size, files, directories
        directories += 1
        if depth > 128 or directories > spec["max_saved_files"] * 8:
            raise FolderLimit
        with os.scandir(source) as contents:
            for item in contents:
                info = item.stat(follow_symlinks=False)
                relative = f"{prefix}{item.name}"
                if stat.S_ISDIR(info.st_mode):
                    copy_folder(
                        Path(item.path), target / item.name, depth + 1, f"{relative}/"
                    )
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
                    files += 1
                    if (
                        size > spec["max_saved_bytes"]
                        or files > spec["max_saved_files"]
                        or info.st_size > spec["max_file_bytes"]
                        or not valid_relative(relative)
                    ):
                        raise FolderLimit
                    target.mkdir(parents=True, exist_ok=True)
                    descriptor = os.open(item.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(descriptor, "rb") as source_file:
                        with (target / item.name).open("xb") as output_file:
                            shutil.copyfileobj(source_file, output_file, length=262_144)

    destination.mkdir()
    copy_folder(WORKSPACE, destination, 0, "")


def baseline_source(baseline: str | None) -> Path:
    source = INPUT / "files" if baseline is None else OUTPUT / f"files-{baseline}"
    return source if source.is_dir() else INPUT / "files"


def restore_baseline(baseline: str | None) -> None:
    restore(baseline_source(baseline))


def changed_limit_file(destination: Path, baseline: str | None, limit: int) -> bool:
    source = baseline_source(baseline)
    for folder, _, names in os.walk(destination):
        for name in names:
            item = Path(folder) / name
            try:
                if item.stat().st_size != limit:
                    continue
                other = source / item.relative_to(destination)
                if not other.is_file() or not same_contents(item, other, shallow=False):
                    return True
            except OSError:
                return True
    return False


def write_outcome(operation_id: str, result: dict) -> None:
    draft = OUTPUT / f"outcome-{operation_id}.tmp"
    draft.write_text(json.dumps(result))
    draft.replace(OUTPUT / f"outcome-{operation_id}.json")


def change_file(spec: dict) -> dict:
    relative = spec["path"]
    if not valid_relative(relative):
        return {"reason": "invalid_path"}
    target = WORKSPACE / relative
    kind = spec["kind"]
    # The previous job has been normalized and its child processes stopped.
    if any(parent.is_symlink() for parent in target.parents if parent != WORKSPACE):
        return {"reason": "invalid_path"}
    if target.is_symlink() or (target.exists() and not target.is_file()):
        return {"reason": "invalid_path"}
    if kind in ("edit", "remove") and not target.is_file():
        return {"reason": "file_not_found"}
    try:
        if kind == "remove":
            target.unlink()
        elif kind == "edit":
            if target.stat().st_size > 1_048_576:
                return {"reason": "size_limit"}
            original = target.read_text(encoding="utf-8", newline="")
            old = spec["old_text"]
            start = original.find(old)
            if start < 0 or original.find(old, start + 1) >= 0:
                return {"reason": "edit_conflict", "message": "Choose original text that matches exactly once in the file"}
            target.write_text(original[:start] + spec["new_text"] + original[start + len(old):], encoding="utf-8", newline="")
        elif kind in ("write", "import"):
            target.parent.mkdir(parents=True, exist_ok=True)
            if kind == "write":
                target.write_text(spec["text"], encoding="utf-8", newline="")
            else:
                shutil.copyfile(INPUT / f"import-{spec['operation_id']}", target)
        else:
            return {"reason": "invalid_operation"}
    except UnicodeDecodeError:
        return {"reason": "invalid_text"}
    except (FileExistsError, NotADirectoryError, IsADirectoryError):
        return {"reason": "invalid_path"}
    except OSError:
        return {"reason": "size_limit"}
    return {"reason": None}


def process_job(path: Path, spec: dict, baseline: str | None) -> str | None:
    operation_id = str(spec["operation_id"])
    skill_id = spec.get("staged_skill_id")
    if spec.get("kind", "run") == "run":
        result = run_job(spec, operation_id, spec.get("staged_skill_name"))
    else:
        result = change_file(spec)
    destination = OUTPUT / f"files-{operation_id}"
    if result["reason"] in (None, "code_error"):
        remove_path(destination)
        try:
            snapshot(spec, destination)
            if result["reason"] == "code_error" and changed_limit_file(
                destination, baseline, spec["max_file_bytes"]
            ):
                raise FolderLimit
        except FolderLimit:
            remove_path(destination)
            result["reason"] = "size_limit"
    if result["reason"] in (None, "code_error"):
        normalize(WORKSPACE)
        if baseline is not None and baseline != operation_id:
            remove_path(OUTPUT / f"files-{baseline}")
        baseline = operation_id
        if skill_id is not None:
            result["imported_skill_id"] = skill_id
    else:
        restore_baseline(baseline)
    write_outcome(operation_id, result)
    try:
        path.unlink()
    except OSError:
        pass
    kill_children()
    reap_children()
    return baseline


def run_job(spec: dict, operation_id: str, skill_name: str | None) -> dict:
    if skill_name is not None:
        root = WORKSPACE / ".skills"
        try:
            if root.is_symlink():
                raise OSError("The skills directory is a symbolic link")
            root.mkdir(exist_ok=True)
            own_and_mode(root, 0o750)
            target = root / skill_name
            shutil.copytree(INPUT / f"skill-{operation_id}", target)
            normalize(target)
        except OSError:
            return {"reason": "skill_import_error", "message": "Could not install the skill in the workspace"}
    return execute(spec, spec["code"].encode("utf-8"))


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
    restore(INPUT / "files")
    saved_baseline = INPUT / "baseline"
    baseline = saved_baseline.read_text() if saved_baseline.is_file() else None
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
                    baseline = process_job(path, spec, baseline)
                except Exception:
                    restore_baseline(baseline)
                    write_outcome(
                        operation_id,
                        {"reason": "internal_error", "message": "The sandbox could not finish the job"},
                    )
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    kill_children()
                    reap_children()
                if STOP or SHUTDOWN.exists():
                    break
            continue
        time.sleep(POLL_SECONDS)
    kill_children()
    reap_children()
    READY.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
