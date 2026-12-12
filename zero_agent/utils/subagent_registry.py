"""Small append-only event log shared by desktop sessions and CLI subagents."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


REGISTRY_ENV = "ZERO_AGENT_SUBAGENT_REGISTRY"
SESSION_ID_ENV = "ZERO_AGENT_DESKTOP_SESSION_ID"
PARENT_AGENT_ID_ENV = "ZERO_AGENT_PARENT_AGENT_ID"
EXIT_AFTER_ROUND_ENV = "ZERO_AGENT_TASK_EXIT_AFTER_ROUND"
# Local --task --nobg protocol. Only the manager publishes this worker's
# events. Its absolute monotonic deadline, unlike its ID, is inherited.
MANAGED_AGENT_ID_ENV = "ZERO_AGENT_MANAGED_SUBAGENT_ID"
DEADLINE_ENV = "ZERO_AGENT_SUBAGENT_DEADLINE"
MANAGED_GROUP_ENV = "ZERO_AGENT_SUBAGENT_GROUP"
MANAGED_TASK_EXITS = {"waiting": 3, "cancelled": 4, "budget_exhausted": 5}
OWNER_CHAIN_ENV = "ZERO_AGENT_WORKER_OWNERS"
NAMESPACE_LEASES_ENV = "ZERO_AGENT_WORKER_NAMESPACE"
WORKER_RESULT_ENV = "ZERO_AGENT_WORKER_RESULT"
STRICT_FUNC_ENV = "ZERO_AGENT_STRICT_FUNC_RESULT"
_POLL = 0.05
_CANCEL_GRACE = 0.25


def _lock_owner(stream) -> bool:
    """Try a nonblocking kernel lease. Closing the handle releases it on exit."""
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


class WorkerLifetime:
    """An owned handle passed across shell launches by a unique path."""

    def __init__(self, path: str | None = None, *, directory: str | None = None):
        if path:
            self.path = path
            self._stream = open(path, "x+b", buffering=0)
        else:
            fd, self.path = tempfile.mkstemp(prefix=".za-worker-", dir=directory)
            self._stream = os.fdopen(fd, "r+b", buffering=0)
        try:
            if not _lock_owner(self._stream):
                raise OSError("cannot lock worker lifetime")
        except OSError:
            self.close()
            raise

    def extend(self, env: dict[str, str]) -> None:
        paths = json.loads(env.get(OWNER_CHAIN_ENV) or "[]")
        env[OWNER_CHAIN_ENV] = json.dumps([*paths, self.path])

    def close(self, *, handoff: bool = False) -> None:
        if self._stream.closed:
            return
        try:
            if handoff:
                self._stream.seek(1)
                self._stream.write(b"released")
        finally:
            self._stream.close()
            try:
                os.unlink(self.path)
            except (FileNotFoundError, PermissionError):
                # Windows may keep the file until the last reader closes.
                pass


class WorkerOwners:
    """Retain inherited handles so a successful launcher may hand off and unlink."""

    def __init__(self, env: dict[str, str]):
        self._files = []
        self._lost = False
        try:
            for path in json.loads(env.get(OWNER_CHAIN_ENV) or "[]"):
                self._files.append(open(path, "r+b", buffering=0))
        except OSError:
            self._lost = True
            self.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def active(self) -> bool:
        if self._lost:
            return False
        for stream in self._files:
            if stream.closed or not _lock_owner(stream):
                continue
            stream.seek(1)
            released = stream.read(8) == b"released"
            stream.close()
            if not released:
                self._lost = True
                return False
        return True

    def close(self) -> None:
        for stream in self._files:
            path = stream.name
            if stream.closed:
                continue
            stream.close()
            if os.name == "nt":
                try:
                    with open(path, "r+b", buffering=0) as candidate:
                        removable = _lock_owner(candidate)
                    if removable:
                        os.unlink(path)
                except OSError:
                    pass


@dataclass(frozen=True)
class ScheduledChildScope:
    deadline: float | None
    registry_path: str
    session_id: str
    parent_id: str
    lifetime: WorkerLifetime


def _namespace_anchor(directory: str, argv: list[str]) -> int:
    """Let a PID namespace outlive its script while it holds CLI supervisors."""
    status = subprocess.call(argv)
    staged = os.path.join(directory, "exit.tmp")
    with open(staged, "w", encoding="ascii") as stream:
        stream.write(str(status))
    os.replace(staged, os.path.join(directory, "exit"))
    while any(_namespace_supervisors(directory)):
        time.sleep(_POLL)
    return status


def _namespace_supervisors(directory: str):
    with os.scandir(directory) as files:
        for entry in files:
            if not entry.name.endswith(".owner"):
                continue
            try:
                with open(entry.path, "r+b", buffering=0) as stream:
                    yield not _lock_owner(stream)
            except FileNotFoundError:
                continue


scheduled_child_scope: ContextVar[ScheduledChildScope | None] = ContextVar(
    "scheduled_child_scope", default=None,
)


def new_worker_group(env: dict[str, str]) -> bool:
    """Keep nested launches under their existing owner's process group."""
    if os.name != "posix":
        env[MANAGED_GROUP_ENV] = "0"
        return False
    if env.get(MANAGED_GROUP_ENV) == "1":
        return False
    env[MANAGED_GROUP_ENV] = "1"
    return True


def signal_owned_worker(proc: subprocess.Popen, own_group: bool, *, force: bool) -> None:
    """Signal a direct child, or its new session while its leader is unreaped."""
    if proc.returncode is not None:
        return
    if own_group:
        try:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can report EPERM once only the unreaped leader remains.
            if force and proc.poll() is None:
                raise
    elif force:
        proc.kill()
    else:
        proc.terminate()


def stop_owned_workers(workers: list[tuple[subprocess.Popen, bool]]) -> None:
    """Keep each POSIX group leader unreaped throughout escalation."""
    if not workers:
        return
    for proc, group in workers:
        signal_owned_worker(proc, group, force=False)
    if any(group for _, group in workers):
        time.sleep(_CANCEL_GRACE)
    for proc, group in workers:
        signal_owned_worker(proc, group, force=True)
    reap_by = time.monotonic() + 1.0
    for proc, _ in workers:
        proc.wait(timeout=max(0, reap_by - time.monotonic()))


def _owner_path(registry_path: str, agent_id: str) -> str:
    return f"{registry_path}.{agent_id}.owner"


def registry_owner_alive(registry_path: str, agent_id: str) -> bool:
    """Check a supervisor lease without opening or signalling a recorded PID."""
    if not registry_path or not re.fullmatch(r"subagent-[0-9a-f]{32}", agent_id):
        return False
    try:
        with open(_owner_path(registry_path, agent_id), "r+b", buffering=0) as stream:
            return not _lock_owner(stream)
    except OSError:
        return False


def worker_owner_lease(registry_path: str, agent_id: str) -> WorkerLifetime:
    if not registry_path:
        return WorkerLifetime()
    os.makedirs(os.path.dirname(os.path.abspath(registry_path)), mode=0o700, exist_ok=True)
    return WorkerLifetime(_owner_path(registry_path, agent_id))


def report_worker_result(status: str, reason: str, *, terminal: bool) -> None:
    path = os.environ.get(WORKER_RESULT_ENV)
    if path and not append_subagent_event(path, {"status": status, "reason": reason, "terminal": terminal}):
        raise OSError("cannot publish CLI worker result")


def supervise_cli_worker(
    argv: list[str], io_dir: str, *, output_path: str = "",
    pid_ready=None, stdout=None, stderr=None, name: str = "",
) -> int:
    """Keep an owning subprocess handle for a CLI task through model calls and reply waits."""
    import uuid

    from zero_agent.utils.upgrade import pinned_module_argv

    env = os.environ.copy()
    inherited = env.get(DEADLINE_ENV)
    deadline = float(inherited) if inherited else None
    registry = env.get(REGISTRY_ENV, "")
    agent_id = f"subagent-{uuid.uuid4().hex}"
    parent_id = env.get(PARENT_AGENT_ID_ENV, "")
    group = os.name == "posix"
    env[MANAGED_AGENT_ID_ENV] = agent_id
    namespace = env.get(NAMESPACE_LEASES_ENV)
    env[MANAGED_GROUP_ENV] = "1" if group else "0"

    def interruption(parents):
        if take_subagent_cancel(registry, agent_id):
            return "cancelled", "user_cancelled"
        if deadline is not None and time.monotonic() >= deadline:
            return "budget_exhausted", "subagent_deadline"
        if not parents.active():
            return "cancelled", "owner_stopped"
        return None

    record = subagent_record(
        agent_id, parent_id, io_dir, None, group, output_path=output_path, name=name,
    )
    record.update(cancel_supported=bool(registry), session_id=env.get(SESSION_ID_ENV, ""))
    with WorkerOwners(env) as parents, tempfile.TemporaryDirectory(prefix="za-result-") as results:
        if stopped := interruption(parents):
            status, reason = stopped
            record.update(status=status, reason=reason, updated_at=time.time(), terminal=True)
            append_subagent_event(registry, record)
            return MANAGED_TASK_EXITS[status] if env.get(STRICT_FUNC_ENV) == "1" else 1
        env.pop(OWNER_CHAIN_ENV, None)
        result = os.path.join(results, "terminal.json")
        env[WORKER_RESULT_ENV] = result
        lease = worker_owner_lease(registry, agent_id)
        namespace_lease = None
        try:
            namespace_lease = WorkerLifetime(os.path.join(namespace, f"{agent_id}.owner")) if namespace else None
            lease.extend(env)
            proc = subprocess.Popen(
                pinned_module_argv("zero_agent.runners.cli", *argv),
                env=env, stdout=stdout, stderr=stderr, start_new_session=group,
            )
            record["pid"] = proc.pid
            append_subagent_event(registry, record)
            terminal = None
            offset = 0
            state: dict[str, Any] = {}
            try:
                if pid_ready is not None:
                    pid_ready(proc.pid)
                while True:
                    terminal = interruption(parents)
                    if terminal or proc.poll() is not None:
                        break
                    updates, offset = read_subagent_events(result, offset)
                    if updates:
                        state = updates[-1]
                        status = state["status"]
                        if not state["terminal"] and status != record["status"]:
                            record.update(status=status, reason=state["reason"], updated_at=time.time())
                            append_subagent_event(registry, record)
                    time.sleep(_POLL)
            except KeyboardInterrupt:
                terminal = ("cancelled", "keyboard_interrupt")
            finally:
                if proc.returncode is None:
                    stop_owned_workers([(proc, group)])
                updates, _ = read_subagent_events(result, offset)
                if updates:
                    state = updates[-1]
                if terminal:
                    status, reason = terminal
                elif state.get("terminal"):
                    status, reason = state["status"], state["reason"]
                else:
                    status, reason = "failed", "worker_exited_without_result"
                if terminal and not group:
                    reason += "_direct_child_only"
                record.update(status=status, reason=reason, updated_at=time.time(), terminal=True)
                append_subagent_event(registry, record)
                take_subagent_cancel(registry, agent_id)
            if env.get(STRICT_FUNC_ENV) == "1":
                return MANAGED_TASK_EXITS.get(status, 1) if status != "completed" else int(proc.returncode != 0)
            if terminal:
                return 0 if status == "cancelled" and reason.startswith("user_cancelled") else 1
            return proc.returncode if proc.returncode >= 0 else 1
        finally:
            lease.close()
            if namespace_lease is not None:
                namespace_lease.close()


def subagent_record(
    agent_id: str,
    parent_id: str,
    io_dir: str,
    pid: int | None,
    detached: bool,
    *,
    name: str = "",
    output_path: str = "",
) -> dict[str, Any]:
    """Build the desktop record shared by self-reporting and managed workers."""
    directory = os.path.abspath(os.path.expanduser(io_dir))
    now = time.time()
    return {
        "id": agent_id,
        "name": name or os.path.basename(directory) or "Subagent",
        "type": "subagent",
        "status": "running",
        "created_at": now,
        "updated_at": now,
        "reason": "",
        "parent_id": parent_id,
        "pid": pid,
        "detached": detached,
        "task_dir": directory,
        "output_path": os.path.abspath(output_path) if output_path else os.path.join(directory, "output.txt"),
    }


def append_subagent_event(path: str, event: dict[str, Any]) -> bool:
    """Append one JSON event atomically enough for concurrent local workers."""
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        payload = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def read_subagent_events(path: str, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Read complete JSON lines added since ``offset`` and return the new offset."""
    try:
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if offset < 0 or offset > size:
                offset = 0
            stream.seek(offset)
            chunk = stream.read()
    except OSError:
        return [], offset

    last_newline = chunk.rfind(b"\n")
    if last_newline < 0:
        return [], offset
    complete = chunk[: last_newline + 1]
    events: list[dict[str, Any]] = []
    for line in complete.splitlines():
        try:
            value = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            events.append(value)
    return events, offset + len(complete)


def _cancel_path(registry_path: str, agent_id: str) -> str:
    if not registry_path or not re.fullmatch(r"subagent-[0-9a-f]{32}", agent_id):
        return ""
    return os.path.join(registry_path + ".cancel", agent_id)


def request_subagent_cancel(registry_path: str, agent_id: str) -> bool:
    """Route a request by registry and worker identity, never by its PID."""
    path = _cancel_path(registry_path, agent_id)
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        return True
    except OSError:
        return False
    return True


def take_subagent_cancel(registry_path: str, agent_id: str) -> bool:
    """Consume the request for an identity the caller created and still owns."""
    path = _cancel_path(registry_path, agent_id)
    if not path:
        return False
    try:
        os.unlink(path)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    import sys

    raise SystemExit(_namespace_anchor(sys.argv[1], sys.argv[2:]))
