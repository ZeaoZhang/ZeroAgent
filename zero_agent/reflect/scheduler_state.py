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
import re
import time
from pathlib import Path
from typing import Any, Optional

# Tasks that do not declare ``enabled`` stay disabled.  Previously the CLI
# skipped them while the desktop panel displayed them as enabled; both now use
# this single fail-closed default so no legacy task starts unexpectedly.
DEFAULT_ENABLED = False
MAX_CONSUMED_REPLIES = 50
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]")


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
        if data is not None:
            return data
    return {"tasks": {}}


def save_state(
    state: dict[str, Any],
    tasks_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Atomically persist the scheduler ledger."""

    root = scheduler_tasks_dir(tasks_dir)
    os.makedirs(root, exist_ok=True)
    target = state_path(root)
    tmp = str(target) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False, indent=2, sort_keys=True)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, target)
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
        reply = read_reply(path.stem, root)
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
        reply = read_reply(tid, root)
        out.append({
            "name": tid,
            "run_id": str(entry.get("run_id") or ""),
            "wait_id": str(entry.get("wait_id") or ""),
            "waiting_epoch": int(entry.get("waiting_epoch") or 0),
            "attempts": int(entry.get("attempts") or 0),
            "kind": str(waiting.get("kind") or "ask_user"),
            "question": str(waiting.get("question") or ""),
            "candidates": list(waiting.get("candidates") or []),
            "since": float(waiting.get("since") or 0.0),
            "pending_reply": bool(reply),
        })
    return out


# ---------------------------------------------------------------------------
# Durable replies
# ---------------------------------------------------------------------------

def _safe_name(tid: str) -> str:
    """Return a filesystem-safe task id fragment."""

    return _SANITIZE_RE.sub("_", str(tid or ""))[:100] or "task"


def reply_path(
    tid: str,
    tasks_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the durable reply inbox path for one task."""

    return replies_dir(tasks_dir) / f"{_safe_name(tid)}.json"


def _reply_identity(entry: dict[str, Any], tid: str, answer: str) -> str:
    """Return the idempotency key for one reply to one waiting occurrence."""

    raw = "\n".join((
        str(tid),
        str(entry.get("run_id") or ""),
        str(entry.get("wait_id") or ""),
        str(entry.get("waiting_epoch") or 1),
        " ".join(str(answer or "").split()),
    ))
    return "reply-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def read_reply(
    tid: str,
    tasks_dir: str | os.PathLike[str] | None = None,
) -> Optional[dict[str, Any]]:
    """Read a queued reply; malformed/absent files yield ``None``."""

    try:
        with open(reply_path(tid, tasks_dir), encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") else None


def clear_reply(
    tid: str,
    tasks_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Delete one queued reply if it still exists."""

    try:
        os.remove(reply_path(tid, tasks_dir))
    except OSError:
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
    if run_id and current_run and run_id != current_run:
        return False, (
            f"Stale reply for {tid}: run {run_id} is not the current waiting run "
            f"({current_run})."
        )
    if wait_id and current_wait and wait_id != current_wait:
        return False, (
            f"Stale reply for {tid}: question {wait_id} is no longer waiting "
            f"({current_wait})."
        )

    rid = str(reply_id or "").strip() or _reply_identity(entry, tid, answer)
    consumed = [str(item) for item in entry.get("consumed_replies") or []]
    if rid in consumed:
        return False, f"Reply for {tid} was already consumed."

    existing = read_reply(tid, root)
    if existing is not None:
        existing_wait = str(existing.get("wait_id") or "")
        existing_run = str(existing.get("run_id") or "")
        stale = (
            (existing_wait and current_wait and existing_wait != current_wait)
            or (existing_run and current_run and existing_run != current_run)
        )
        if stale:
            # Leftover from an earlier question of the same task; it must not
            # block the current one (and will never be consumed).
            clear_reply(tid, root)
        elif str(existing.get("id") or "") == rid:
            return False, f"Reply for {tid} is already queued."
        else:
            return False, (
                f"A different reply is already queued for {tid}; "
                "wait until the scheduler resumes it."
            )

    payload = {
        "id": rid,
        "text": answer,
        "created_at": time.time(),
        "run_id": current_run,
        "wait_id": current_wait,
        "waiting_epoch": int(entry.get("waiting_epoch") or 1),
    }
    directory = replies_dir(root)
    os.makedirs(directory, exist_ok=True)
    target = reply_path(tid, root)
    tmp = str(target) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, target)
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
