import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.core.config import WorkerSettings

CONTAINER_LABEL = "org.nivritcore.sandbox=true"
CONVERSATION_LABEL = "org.nivritcore.conversation"
READY = "ready"
SHUTDOWN = "shutdown"
POLL_SECONDS = 0.05
STARTUP_SECONDS = 60


class SandboxError(Exception):
    pass


@dataclass(frozen=True)
class Sandbox:
    conversation_id: UUID
    name: str
    input: Path
    output: Path
    created: bool = False


@dataclass(frozen=True)
class Container:
    name: str
    conversation_id: UUID | None


def docker(*args: str, timeout: int = 15, required: bool = True) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["docker", *args], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SandboxError("Docker is unavailable or exceeded its command timeout") from None
    if required and result.returncode:
        raise SandboxError("Docker rejected the sandbox operation")
    return result


def sandbox_options(settings: WorkerSettings, conversation_id: UUID | None = None) -> list[str]:
    options = [
        "--runtime=runsc", "--pull=never", "--network=none", "--ipc=none",
        "--read-only", "--init=false", "--cap-drop=ALL", "--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE",
        "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=KILL",
        "--security-opt=no-new-privileges", "--user=0:0",
        f"--memory={settings.sandbox_memory_bytes}", f"--memory-swap={settings.sandbox_memory_bytes}",
        f"--cpus={settings.sandbox_cpus}", f"--pids-limit={settings.sandbox_processes}",
        f"--ulimit=nproc={settings.sandbox_processes}:{settings.sandbox_processes}",
        "--ulimit=nofile=512:512", "--ulimit=core=0:0",
        f"--tmpfs=/workspace:rw,noexec,nosuid,nodev,size={settings.max_saved_bytes}",
        f"--tmpfs=/tmp:rw,noexec,nosuid,nodev,size={settings.sandbox_scratch_bytes}",
        "--log-driver=none", f"--label={CONTAINER_LABEL}",
    ]
    if conversation_id is not None:
        options.append(f"--label={CONVERSATION_LABEL}={conversation_id}")
    return options


def container_name(conversation_id: UUID) -> str:
    return f"nivritcore-{conversation_id}"


def paths(settings: WorkerSettings, conversation_id: UUID) -> tuple[Path, Path]:
    root = settings.work_root / "sandboxes" / str(conversation_id)
    return root / "in", root / "out"


def handle(
    settings: WorkerSettings, conversation_id: UUID, created: bool = False,
    name: str | None = None,
) -> Sandbox:
    source, output = paths(settings, conversation_id)
    return Sandbox(
        conversation_id, name or container_name(conversation_id), source, output, created,
    )


def inspect(name: str) -> dict | None:
    result = docker("inspect", "--format", "{{json .State}}", name, required=False)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError):
        return None


def is_running(name: str) -> bool:
    state = inspect(name)
    return bool(state and state.get("Running"))


def wait_ready(container: Sandbox, timeout: int = STARTUP_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if (container.output / READY).is_file():
            return
        state = inspect(container.name)
        if state is not None and not state.get("Running"):
            raise SandboxError("Sandbox exited before it was ready")
        if time.monotonic() >= deadline:
            raise SandboxError("Sandbox did not become ready")
        time.sleep(POLL_SECONDS)


def ensure(
    worker_id: UUID, conversation_id: UUID, settings: WorkerSettings, prepare=None,
    snapshot_id: UUID | None = None,
) -> Sandbox:
    container = handle(settings, conversation_id)
    state = inspect(container.name)
    if state is not None and state.get("Running"):
        container.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        return handle(settings, conversation_id)
    baseline = container.output / f"files-{snapshot_id}" if snapshot_id is not None else None
    if baseline is not None and not baseline.is_dir():
        raise SandboxError("The local workspace snapshot is missing")
    removed = docker("rm", "-f", container.name, required=False)
    if removed.returncode and b"No such container" not in removed.stderr:
        raise SandboxError("Docker could not remove the stopped sandbox")
    if container.input.exists():
        shutil.rmtree(container.input)
    container.input.mkdir(mode=0o700, parents=True)
    container.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item in container.output.iterdir():
        if item != baseline:
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
    if baseline is not None:
        shutil.copytree(baseline, container.input / "files")
        (container.input / "baseline").write_text(str(snapshot_id))
    elif prepare is not None:
        prepare(container.input)
    else:
        (container.input / "files").mkdir(mode=0o700)
    try:
        docker(
            "create", f"--name={container.name}",
            *sandbox_options(settings, conversation_id),
            f"--mount=type=bind,source={container.input},target=/nivrit-input,readonly",
            f"--mount=type=bind,source={container.output},target=/nivrit-output",
            settings.sandbox_image,
        )
        docker("start", container.name)
        wait_ready(container)
    except SandboxError:
        if baseline is None:
            stop(container)
        else:
            docker("rm", "-f", container.name, required=False)
        raise
    return handle(settings, conversation_id, created=True)


def submit(
    container: Sandbox, operation_id: UUID, spec: dict, timeout: float,
) -> dict:
    operation = str(operation_id)
    job = dict(spec)
    job["operation_id"] = operation
    path = container.input / f"job-{operation}.json"
    draft = container.input / f"job-{operation}.tmp"
    with draft.open("w", encoding="utf-8") as file:
        json.dump(job, file)
        file.flush()
        os.fsync(file.fileno())
    draft.replace(path)
    outcome = container.output / f"outcome-{operation}.json"
    deadline = time.monotonic() + timeout
    next_inspect = 0.0
    while True:
        if outcome.is_file():
            result = json.loads(outcome.read_text())
            path.unlink(missing_ok=True)
            outcome.unlink(missing_ok=True)
            return result
        now = time.monotonic()
        if now >= next_inspect:
            state = inspect(container.name)
            if state is None:
                if outcome.is_file():
                    continue
                raise SandboxError("Sandbox exited before returning a result")
            if not state.get("Running"):
                if outcome.is_file():
                    continue
                if state.get("OOMKilled"):
                    return {"reason": "memory_limit"}
                raise SandboxError("Sandbox exited before returning a result")
            next_inspect = now + 0.25
        if time.monotonic() >= deadline:
            if outcome.is_file():
                continue
            return {"reason": "time_limit"}
        time.sleep(POLL_SECONDS)


def stop(container: Sandbox | str) -> None:
    if isinstance(container, str):
        docker("stop", "--time=5", container, required=False)
        docker("rm", "-f", container, required=False)
        return
    try:
        container.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        (container.output / SHUTDOWN).write_text("")
    except OSError:
        pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and is_running(container.name):
        time.sleep(POLL_SECONDS)
    docker("stop", "--time=5", container.name, required=False)
    removed = docker("rm", "-f", container.name, required=False)
    if removed.returncode and b"No such container" not in removed.stderr:
        raise SandboxError("Docker could not remove the sandbox")
    shutil.rmtree(container.input, ignore_errors=True)
    shutil.rmtree(container.output, ignore_errors=True)
    try:
        container.input.parent.rmdir()
    except OSError:
        pass


def list_containers() -> list[Container]:
    result = docker(
        "ps", "-a", "--filter", f"label={CONTAINER_LABEL}",
        "--format", f'{{{{.Names}}}}\t{{{{.Label "{CONVERSATION_LABEL}"}}}}',
    )
    containers = []
    for line in result.stdout.decode(errors="replace").splitlines():
        name, _, value = line.partition("\t")
        if not name:
            continue
        try:
            conversation_id = UUID(value.strip())
        except ValueError:
            conversation_id = None
        containers.append(Container(name, conversation_id))
    return containers


def remove_stale() -> None:
    for container in list_containers():
        docker("rm", "-f", container.name, required=False)


def versions(settings: WorkerSettings) -> dict:
    result = docker(
        "run", "--rm", *sandbox_options(settings), settings.sandbox_image, "--tools", timeout=45
    )
    return json.loads(result.stdout)
