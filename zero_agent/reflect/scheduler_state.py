"""Durable scheduler state shared by the scheduler, CLI and desktop bridge.

This module deliberately has no import-time side effects: the CLI/desktop may
inspect or answer scheduled runs while another process owns the scheduler
lock.  Every path helper resolves ``ZA_SCHED_TASKS_DIR`` at call time so tests
and embedded callers can point at isolated directories.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from zero_agent.utils.subagent_registry import read_subagent_events

# Tasks that do not declare ``enabled`` stay disabled.  Previously the CLI
# skipped them while the desktop panel displayed them as enabled; both now use
# this single fail-closed default so no legacy task starts unexpectedly.
DEFAULT_ENABLED = False
MAX_CONSUMED_REPLIES = 50
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]")
_ABNORMAL_EXECUTION = {"failed", "gave_up", "cancelled", "budget_exhausted", "interrupted"}
_ABNORMAL_DELIVERY = {"blocked", "failed"}


def scheduler_tasks_dir(tasks_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the scheduler runtime directory.

    Args:
        tasks_dir: Explicit override; otherwise ``ZA_SCHED_TASKS_DIR`` or the
            project-root ``sche_tasks`` directory.

    Returns:
        Absolute resolved directory path.
    """

    if tasks_dir:
        return Path(tasks_dir).expanduser().resolve()
    env = os.environ.get("ZA_SCHED_TASKS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    from zero_agent.core.config import project_root

    return (Path(project_root()) / "sche_tasks").resolve()


def done_dir(tasks_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the directory scheduled reports are written to."""

    return scheduler_tasks_dir(tasks_dir) / "done"


def replies_dir(tasks_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the directory holding one durable reply file per task."""

    return scheduler_tasks_dir(tasks_dir) / "replies"


def state_path(tasks_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the append-only scheduler ledger path."""

    return scheduler_tasks_dir(tasks_dir) / ".state.json"


def legacy_state_path(tasks_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the pre-rename ledger path (``state.json``)."""

    return scheduler_tasks_dir(tasks_dir) / "state.json"


def task_enabled(task: dict[str, Any]) -> bool:
    """Return whether a task definition is enabled."""

    return bool(task.get("enabled", DEFAULT_ENABLED))


def read_ledger(path: str | os.PathLike[str]) -> Optional[dict[str, Any]]:
    """Read a ledger file; only ``{"tasks": {...}}`` shaped data is a ledger."""

    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
        return data
    return None


def load_state(tasks_dir: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load the scheduler ledger, migrating the legacy path when present."""

    for path in (state_path(tasks_dir), legacy_state_path(tasks_dir)):
        data = read_ledger(path)
        if data is None and path.name == ".state.json" and path.exists():
            raise ValueError("Invalid scheduler ledger; refusing to replay tasks")
        if data is not None:
            if any(not isinstance(entry, dict) for entry in data["tasks"].values()):
                raise ValueError("Invalid scheduler ledger task entry")
            return data
    return {"tasks": {}}


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _windows_move(source: Path, target: Path, *, replace: bool) -> None:
    from ctypes import WinDLL, WinError, get_last_error, wintypes

    move = WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    write_through, replace_existing = 0x8, 0x1
    flags = write_through | (replace_existing if replace else 0)
    if not move(str(source), str(target), flags):
        raise WinError(get_last_error())


def _install_inbox_file(source: Path, target: Path) -> bool:
    if os.name == "nt":
        try:
            _windows_move(source, target, replace=False)
        except FileExistsError:
            return False
        return True

    import fcntl

    # Serialize the no-replacement check and rename between CLI/browser writers.
    # An ordinary rename keeps inbox files eligible for hard-link-safe backups.
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            target.lstat()
        except FileNotFoundError:
            os.replace(source, target)
            os.fsync(fd)
        else:
            return False
    finally:
        os.close(fd)
    _sync_directory(target.parent.parent)
    return True


def save_state(
    state: dict[str, Any],
    tasks_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Atomically persist the scheduler ledger."""

    root = scheduler_tasks_dir(tasks_dir)
    os.makedirs(root, exist_ok=True)
    target = state_path(root)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as fp:
            tmp = Path(fp.name)
            json.dump(state, fp, ensure_ascii=False, indent=2, sort_keys=True)
            fp.flush()
            os.fsync(fp.fileno())
        # Delivery must not proceed until the renamed claim is durable.
        if os.name == "nt":
            _windows_move(tmp, target, replace=True)
        else:
            os.replace(tmp, target)
            _sync_directory(root)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    # Only remove the legacy file when it really is a ledger; a task named
    # ``state.json`` must survive.
    legacy = legacy_state_path(root)
    if read_ledger(legacy) is not None:
        try:
            os.remove(legacy)
        except OSError:
            pass


def task_state(state: dict[str, Any], tid: str) -> dict[str, Any]:
    """Return the mutable ledger entry for one task id."""

    return state.setdefault("tasks", {}).setdefault(tid, {})


def read_task(
    tid: str,
    tasks_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Read one task definition; malformed/missing files yield ``{}``."""

    try:
        with open(scheduler_tasks_dir(tasks_dir) / f"{tid}.json", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _public_run(run: dict) -> dict:
    """Keep report paths and internal delivery fingerprints off the wire."""
    return {key: value for key, value in run.items() if not key.startswith("_")}


def child_registry_path(root, run_id: str) -> Path:
    return scheduler_tasks_dir(root) / "children" / hashlib.sha256(run_id.encode()).hexdigest() / "events.jsonl"


def _child_summary(root, run_id: str) -> dict[str, int]:
    owned = {run_id}
    latest = {}
    path = child_registry_path(root, run_id)
    for registry in (path.parent.with_suffix(".jsonl"), path):
        events, _ = read_subagent_events(str(registry))
        for event in events:
            child = event.get("id")
            if isinstance(child, str) and str(event.get("parent_id")) in owned:
                owned.add(child)
                latest[child] = str(event.get("status") or "unknown")
    result = {}
    for status in latest.values():
        result[status] = result.get(status, 0) + 1
    return result


def list_runs(tasks_dir=None, *, task_id: str = "", limit: int = 20,
              include_unresolved: bool = False) -> list[dict]:
    """Return recent history and optionally the outstanding and current abnormal runs."""
    state = load_state(tasks_dir)
    runs = state.get("runs", {})
    if not isinstance(runs, dict):
        raise ValueError("Invalid scheduler run history")
    tasks = state["tasks"]
    selected = []
    for run_id, run in runs.items():
        if (not isinstance(run, dict) or run.get("run_id") != run_id
                or not isinstance(run.get("name"), str)
                or type(run.get("started_at")) not in (int, float)
                or not isinstance(run.get("status"), str)
                or not isinstance(run.get("delivery_status"), str)
                or (run["delivery_status"] == "unknown"
                    and (type(run.get("delivery_attempts")) is not int or run["delivery_attempts"] < 1))):
            raise ValueError("Invalid scheduler run history")
        if not task_id or run["name"] == task_id:
            selected.append(run)
    if include_unresolved:
        for name, entry in tasks.items():
            status = entry.get("last_status")
            if (task_id and name != task_id) or not isinstance(status, str) or status not in _ABNORMAL_EXECUTION:
                continue
            run_id = entry.get("run_id") or ""
            if not isinstance(run_id, str):
                raise ValueError("Invalid scheduler run identity")
            if run_id in runs:
                continue
            try:
                started_at = float(entry.get("last_started_at") or 0)
                finished_at = float(entry.get("last_finished_at") or 0)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Invalid scheduler run timestamps") from exc
            # A task-only ledger has no history row or delivery intent to resolve.
            selected.append({
                "run_id": run_id, "name": name, "status": status,
                "started_at": started_at, "finished_at": finished_at,
                "verification": "unverified", "delivery_status": "draft", "delivery_attempts": 0,
            })
    selected.sort(key=lambda run: run["started_at"], reverse=True)
    rows = []
    for index, run in enumerate(selected):
        unknown = run.get("delivery_status") == "unknown"
        entry = tasks.get(run["name"])
        is_current = entry is not None and (entry.get("run_id") or "") == run["run_id"]
        if index >= limit:
            if not include_unresolved:
                break
            if not (unknown or is_current and (
                run["status"] in _ABNORMAL_EXECUTION or run["delivery_status"] in _ABNORMAL_DELIVERY
            )):
                continue
        children = _child_summary(tasks_dir, run["run_id"]) if run["run_id"] else {}
        row = dict(_public_run(run), children=children, is_current=is_current)
        if unknown:
            row["pending_decision"] = decision_path(tasks_dir, run).is_file()
        rows.append(row)
    return rows


def decision_path(root, run: dict) -> Path:
    # Each uncertain attempt needs its own explicit decision. A late reply
    # must not authorize a second resend of the same report.
    identity = f'{run["run_id"]}:{run["delivery_attempts"]}'.encode()
    return scheduler_tasks_dir(root) / "decisions" / hashlib.sha256(identity).hexdigest()


@contextmanager
def delivery_decision_lock(root: Path):
    """Serialize decision eligibility, publication and durable consumption across processes."""
    directory = root / "decisions"
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def _stage_inbox_file(directory: Path, contents: str):
    directory.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False,
        ) as fp:
            tmp = Path(fp.name)
            fp.write(contents)
            fp.flush()
            os.fsync(fp.fileno())
        yield tmp
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _publish_once(path: Path, contents: str) -> bool:
    """Install a complete inbox file without overwriting a concurrent writer."""
    with _stage_inbox_file(path.parent, contents) as tmp:
        return _install_inbox_file(tmp, path)


def resolve_delivery(run_id: str, decision: str, tasks_dir=None, *, expected_attempt: int) -> tuple[bool, str]:
    """Queue a decision about the exact delivery attempt observed by the operator."""
    if decision not in {"sent", "unsent"}:
        return False, "Expected sent or unsent."
    if type(expected_attempt) is not int or expected_attempt < 1:
        return False, "The delivery attempt changed. Refresh before confirming."
    root = scheduler_tasks_dir(tasks_dir)
    with _stage_inbox_file(root / "decisions", decision) as tmp, delivery_decision_lock(root):
        run = load_state(root).get("runs", {}).get(run_id)
        if not run or run["delivery_status"] != "unknown":
            return False, "No unknown delivery for this run."
        if run["delivery_attempts"] != expected_attempt:
            return False, "The delivery attempt changed. Refresh before confirming."
        if not _install_inbox_file(tmp, decision_path(root, run)):
            return False, "Delivery decision already queued."
    return True, "Delivery decision queued for the scheduler."


def list_tasks(
    tasks_dir: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return task metadata enriched with the durable run state.

    The shape keeps the historical ``name/path/schedule/enabled`` keys so
    existing frontends keep working, and adds run status/waiting details for
    the CLI and desktop panels.
    """

    root = scheduler_tasks_dir(tasks_dir)
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    state = load_state(root)
    entries = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    for path in sorted(root.glob("*.json")):
        if path.name.startswith("."):
            continue
        if path.name == "state.json" and read_ledger(path) is not None:
            # Legacy ledger, not a task definition.
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        entry = entries.get(path.stem) if isinstance(entries, dict) else None
        if not isinstance(entry, dict):
            entry = {}
        waiting = entry.get("waiting")
        if not isinstance(waiting, dict):
            waiting = {}
        reply = read_reply(path.stem, root, entry=entry) if entry.get("last_status") == "waiting" else None
        out.append({
            "name": path.stem,
            "path": str(path),
            "schedule": data.get("schedule") or data.get("cron") or data.get("every") or "",
            "enabled": bool(data.get("enabled", DEFAULT_ENABLED)),
            "status": str(entry.get("last_status") or ""),
            "run_id": str(entry.get("run_id") or ""),
            "wait_id": str(entry.get("wait_id") or ""),
            "waiting_epoch": int(entry.get("waiting_epoch") or 0),
            "attempts": int(entry.get("attempts") or 0),
            "last_error": str(entry.get("last_error") or ""),
            "waiting": waiting,
            "pending_reply": bool(reply),
            **_public_run(state.get("runs", {}).get(entry.get("run_id"), {})),
        })
    return out


def list_waiting(
    tasks_dir: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return tasks paused on a human reply, including queued reply state."""

    root = scheduler_tasks_dir(tasks_dir)
    state = load_state(root)
    entries = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    out: list[dict[str, Any]] = []
    for tid in sorted(entries):
        entry = entries[tid]
        if not isinstance(entry, dict) or entry.get("last_status") != "waiting":
            continue
        waiting = entry.get("waiting")
        if not isinstance(waiting, dict):
            waiting = {}
        try:
            reply = read_reply(tid, root, entry=entry)
            epoch = int(entry.get("waiting_epoch") or 0)
            attempts = int(entry.get("attempts") or 0)
            candidates = list(waiting.get("candidates") or [])
            since = float(waiting.get("since") or 0.0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid scheduler waiting metadata") from exc
        out.append({
            "name": tid,
            "run_id": str(entry.get("run_id") or ""),
            "wait_id": str(entry.get("wait_id") or ""),
            "waiting_epoch": epoch,
            "attempts": attempts,
            "kind": str(waiting.get("kind") or "ask_user"),
            "question": str(waiting.get("question") or ""),
            "candidates": candidates,
            "since": since,
            "pending_reply": bool(reply),
        })
    return out


# ---------------------------------------------------------------------------
# Durable replies
# ---------------------------------------------------------------------------

def _wait_identity(entry: dict[str, Any]) -> tuple[str, str, int]:
    return (
        str(entry.get("run_id") or ""),
        str(entry.get("wait_id") or ""),
        int(entry.get("waiting_epoch") or 1),
    )


def _reply_path(tid: str, tasks_dir, entry: dict[str, Any]) -> Path:
    # Keep the flat .json layout recognized by scheduler backups.
    key = json.dumps((tid, *_wait_identity(entry))).encode()
    return replies_dir(tasks_dir) / f"{hashlib.sha256(key).hexdigest()}.json"


def _legacy_reply_path(tid: str, tasks_dir) -> Path:
    name = _SANITIZE_RE.sub("_", tid)[:100] or "task"
    return replies_dir(tasks_dir) / f"{name}.json"


def _reply_identity(entry: dict[str, Any], tid: str, answer: str) -> str:
    """Return the idempotency key for one reply to one waiting occurrence."""
    run_id, wait_id, epoch = _wait_identity(entry)
    raw = "\n".join((tid, run_id, wait_id, str(epoch), " ".join(answer.split())))
    return "reply-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _read_reply_file(path: Path, entry: dict[str, Any]) -> Optional[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as fp:
            data = json.load(fp)
        if isinstance(data, dict) and data.get("id") and _wait_identity(data) == _wait_identity(entry):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def read_reply(tid: str, tasks_dir=None, *, entry: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Read the reply matching the entry, including a restored legacy inbox."""
    return (
        _read_reply_file(_reply_path(tid, tasks_dir, entry), entry)
        or _read_reply_file(_legacy_reply_path(tid, tasks_dir), entry)
    )


def clear_reply(tid: str, tasks_dir=None, *, entry: dict[str, Any]) -> None:
    """Clear only the inbox for this waiting occurrence."""
    try:
        _reply_path(tid, tasks_dir, entry).unlink(missing_ok=True)
        legacy = _legacy_reply_path(tid, tasks_dir)
        if _read_reply_file(legacy, entry) is not None:
            legacy.unlink(missing_ok=True)
    except OSError:
        # Consumption is already durable; cleanup cannot prevent the resume.
        pass


def submit_reply(
    tid: str,
    answer: str,
    tasks_dir: str | os.PathLike[str] | None = None,
    *,
    reply_id: str = "",
    run_id: str = "",
    wait_id: str = "",
) -> tuple[bool, str]:
    """Queue an idempotent reply for one specific blocked scheduled run.

    A reply never approves anything by itself: it is handed to the agent's
    pending-task continuation, which keeps the original approval checks.  Only
    the task/wait named here is resumed.  ``run_id``/``wait_id`` make stale
    replies (an old UI tab after the task waited again) fail closed instead of
    answering a later question.

    Args:
        tid: Scheduled task id.
        answer: Reply text exactly as the user wrote it.
        tasks_dir: Scheduler runtime directory override.
        reply_id: Optional explicit idempotency key.
        run_id: Exact durable run id the reply targets.
        wait_id: Exact waiting occurrence id the reply targets.

    Returns:
        ``(queued, message)``.
    """

    tid = str(tid or "").strip()
    answer = str(answer or "").strip()
    run_id = str(run_id or "").strip()
    wait_id = str(wait_id or "").strip()
    if not (tid or run_id or wait_id) or not answer:
        return False, "Usage: /scheduler reply <run-id-or-wait-id> <answer>"
    root = scheduler_tasks_dir(tasks_dir)
    state = load_state(root)
    entries = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    entry = entries.get(tid) if isinstance(entries, dict) else None
    if not tid:
        target = wait_id or run_id
        for task_name, item in entries.items():
            if not isinstance(item, dict):
                continue
            if target == item.get("wait_id"):
                tid, entry, wait_id = task_name, item, target
                break
            if target == item.get("run_id"):
                tid, entry, run_id, wait_id = task_name, item, target, ""
                break
    if not isinstance(entry, dict):
        return False, f"No scheduled run state for {tid or wait_id or run_id}."
    status = str(entry.get("last_status") or "")
    if status != "waiting":
        return False, f"{tid} is not waiting for a reply (status={status or 'idle'})."

    current_run = str(entry.get("run_id") or "")
    current_wait = str(entry.get("wait_id") or "")
    if run_id and run_id != current_run:
        return False, (
            f"Stale reply for {tid}: run {run_id} is not the current waiting run "
            f"({current_run})."
        )
    if wait_id and wait_id != current_wait:
        return False, (
            f"Stale reply for {tid}: question {wait_id} is no longer waiting "
            f"({current_wait})."
        )

    rid = str(reply_id or "").strip() or _reply_identity(entry, tid, answer)
    consumed = [str(item) for item in entry.get("consumed_replies") or []]
    if rid in consumed:
        return False, f"Reply for {tid} was already consumed."

    existing = read_reply(tid, root, entry=entry)
    if existing is not None:
        if existing["id"] == rid:
            return False, f"Reply for {tid} is already queued."
        return False, f"A different reply is already queued for {tid}; wait until the scheduler resumes it."

    payload = {
        "id": rid,
        "text": answer,
        "created_at": time.time(),
        "run_id": current_run,
        "wait_id": current_wait,
        "waiting_epoch": int(entry.get("waiting_epoch") or 1),
    }
    target = _reply_path(tid, root, entry)
    if not _publish_once(target, json.dumps(payload, ensure_ascii=False)):
        return False, f"A reply is already queued for {tid}."

    # The scheduler may have consumed the inbox while another caller was
    # still preparing its reply. A late publication cannot target a new wait.
    latest = load_state(root)["tasks"].get(tid)
    if not isinstance(latest, dict):
        latest = {}
    if latest.get("last_status") != "waiting" or _wait_identity(latest) != _wait_identity(entry):
        target.unlink(missing_ok=True)
        if rid not in (latest.get("consumed_replies") or ()):
            return False, f"Stale reply for {tid}: the question is no longer waiting."
    return True, (
        f"Reply queued for {tid} (run={current_run or '?'} wait={current_wait or '?'}). "
        "Only that waiting run will resume; the scheduler will pick it up on its "
        "next check."
    )


class ScheduledRun(str):
    """A string task prompt carrying durable scheduled-run metadata.

    Subclassing ``str`` keeps reflect modules and duck-typed agents written
    against the legacy ``check() -> str`` protocol working unchanged while the
    reflect runner can detect scheduled runs and isolate their checkpoints.
    """

    kind: str = "start"
    task_id: str = ""
    run_id: str = ""
    checkpoint_session_id: str = ""
    report_path: str = ""
    project_id: str = ""
    task_kind: str = ""
    expected_artifacts: tuple[str, ...] = ()
    reply_id: str = ""
    wait_id: str = ""
    budget_seconds: float | None = None
    execution_elapsed: float | None = None
    child_registry_path: str = ""

    def __new__(cls, prompt: str, **fields: Any) -> "ScheduledRun":
        obj = str.__new__(cls, str(prompt))
        for name, value in fields.items():
            setattr(obj, name, value)
        return obj

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"ScheduledRun(kind={self.kind!r}, task_id={self.task_id!r}, "
            f"run_id={self.run_id!r})"
        )
