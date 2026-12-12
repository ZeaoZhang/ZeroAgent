"""Execution history and report outbox for the single-writer reflect scheduler.

A run and its delivery intent are committed in the same ledger replacement.
Only the report bytes certified by the producing task can leave the scheduler.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from zero_agent.core.artifacts import fingerprint
from zero_agent.extensions.builtin.channels import delivery
from zero_agent.reflect import scheduler_state as ledger

_MAX_ATTEMPTS = 4
_MAX_REPORT_BYTES = 8 * 1024 * 1024
_HISTORY_LIMIT = 200


def _destination(task: dict) -> tuple[str, dict | None]:
    spec = task.get("delivery")
    if not isinstance(spec, dict) or spec.get("mode") != "send":
        return "", None
    alias = spec.get("target")
    if not isinstance(alias, str) or not re.fullmatch(r"[\w.-]{1,80}", alias):
        return "", None
    try:
        targets = json.loads(os.environ.get("ZA_SCHED_DELIVERY_TARGETS", "{}"))
    except ValueError:
        return alias, None
    target = targets.get(alias) if isinstance(targets, dict) else None
    if (not isinstance(target, dict) or set(target) != {"channel", "account_id", "chat_id"}
            or not all(isinstance(v, str) and v.strip() for v in target.values())):
        return alias, None
    return alias, target


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def start(state: dict, name: str, entry: dict, task: dict) -> None:
    runs = state.setdefault("runs", {})
    alias, target = _destination(task)
    spec = task.get("delivery")
    draft = spec is None or (isinstance(spec, dict) and spec.get("mode") == "draft")
    runs[entry["run_id"]] = {
        "name": name, "run_id": entry["run_id"], "status": "running",
        "started_at": entry["last_started_at"], "finished_at": 0,
        "verification": "pending", "target": alias,
        "delivery_status": "draft" if draft else "pending" if target else "blocked",
        "delivery_attempts": 0, "next_delivery_at": 0,
        "delivery_error": "" if draft or target else "invalid_target", "receipt_id": "",
        "_destination": _digest(target) if target else "",
        "_report": Path(entry["report_path"]).name,
    }
    if len(runs) > _HISTORY_LIMIT:
        current = {item.get("run_id") for item in state["tasks"].values() if isinstance(item, dict)}
        for run in sorted(runs.values(), key=lambda row: row["started_at"]):
            if len(runs) <= _HISTORY_LIMIT:
                break
            if (run["run_id"] not in current and run["delivery_status"] in {"sent", "draft", "failed", "blocked"}):
                del runs[run["run_id"]]


def update(state: dict, entry: dict, certificate=None) -> None:
    """Mirror execution state, without granting send rights to legacy runs."""
    run = state.get("runs", {}).get(entry.get("run_id"))
    if not run:
        return
    status = entry["last_status"]
    run["status"] = status
    if status in {"running", "waiting"}:
        return
    run["finished_at"] = entry["last_finished_at"]
    path = entry["report_path"]
    verified = (status == "success" and certificate and certificate.status == "completed"
                and certificate.verify_status in {"pass", "partial_accepted"}
                and path in certificate.verified_artifacts)
    expected = certificate.artifact_digests.get(path) if verified else None
    if expected and fingerprint(path, check_format=True) == expected:
        run["verification"] = "verified"
        run["_sha256"] = expected
    else:
        run["verification"] = "failed" if expected else "unverified"
        if run["delivery_status"] == "pending":
            run.update(delivery_status="blocked", delivery_error="report_not_verified")


def _read_report(root: Path, run: dict) -> bytes:
    name = run["_report"]
    folder = ledger.done_dir(root)
    if Path(name).name != name or folder.is_symlink() or not name.endswith(".md"):
        raise ValueError("Invalid report path")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(folder / name, flags), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_REPORT_BYTES:
            raise ValueError("Invalid report size or type")
        content = file.read(_MAX_REPORT_BYTES + 1)
    if len(content) != info.st_size or hashlib.sha256(content).hexdigest() != run["_sha256"]:
        raise ValueError("Report changed")
    return content


def _deliver(state: dict, run: dict, root: Path, now: float) -> None:
    if run["delivery_attempts"] >= _MAX_ATTEMPTS:
        run.update(delivery_status="failed", delivery_error="retry_limit")
        return
    task = ledger.read_task(run["name"], root)
    alias, target = _destination(task)
    if (task.get("enabled") is not True or not target or alias != run["target"]
            or _digest(target) != run["_destination"]):
        run.update(delivery_status="blocked", delivery_error="destination_changed")
        return
    try:
        content = _read_report(root, run)
    except (OSError, ValueError):
        run.update(delivery_status="blocked", delivery_error="report_changed_or_unavailable")
        return

    # Write-ahead claim: if we lose the process or the acknowledgment, only
    # explicit reconciliation may reopen this delivery. Never retry a timeout.
    run.update(delivery_status="sending", delivery_error="", next_delivery_at=0)
    run["delivery_attempts"] += 1
    ledger.save_state(state, root)
    key = _digest({"run": run["run_id"], "target": run["_destination"], "report": run["_sha256"]})
    try:
        receipt = delivery.send_report(target, run["_report"], content, key)
        if not isinstance(receipt, str) or not receipt.strip():
            raise delivery.DeliveryUnknown("missing_receipt")
    except delivery.DeliveryRetry:
        attempts = run["delivery_attempts"]
        if attempts >= _MAX_ATTEMPTS:
            run.update(delivery_status="failed", delivery_error="retry_limit")
        else:
            run.update(delivery_status="retry", delivery_error="not_sent",
                       next_delivery_at=now + 120 * 2 ** (attempts - 1))
    except delivery.DeliveryBlocked:
        run.update(delivery_status="blocked", delivery_error="channel_rejected")
    except Exception:
        # Do not serialize error text: transport exceptions may contain credentials.
        run.update(delivery_status="unknown", delivery_error="confirmation_required")
    else:
        run.update(delivery_status="sent", receipt_id=receipt, delivered_at=now)


def dispatch(state: dict, tasks_dir: str, now: float) -> None:
    """Reconcile interrupted sends and process one due delivery per scheduler tick."""
    root = Path(tasks_dir)
    changed = False
    due = []
    for run in state.get("runs", {}).values():
        if run["status"] != "success" or run["verification"] != "verified":
            continue
        if run["delivery_status"] == "sending":
            run.update(delivery_status="unknown", delivery_error="confirmation_required")
            changed = True
        if run["delivery_status"] == "unknown":
            with ledger.delivery_decision_lock(root):
                path = ledger.decision_path(root, run)
                try:
                    decision = path.read_bytes()
                except FileNotFoundError:
                    continue
                if decision not in (b"sent", b"unsent"):
                    continue
                if decision == b"sent":
                    run.update(delivery_status="sent", delivery_error="")
                elif run["delivery_attempts"] >= _MAX_ATTEMPTS:
                    run.update(delivery_status="failed", delivery_error="retry_limit")
                else:
                    run.update(delivery_status="pending", delivery_error="")
                run.update(resolved_at=now, resolution=decision.decode())
                ledger.save_state(state, root)
                path.unlink(missing_ok=True)
        if run["delivery_status"] in {"pending", "retry"} and run["next_delivery_at"] <= now:
            due.append(run)
    if due:
        run = min(due, key=lambda row: row["next_delivery_at"] or row["finished_at"])
        _deliver(state, run, root, now)
        changed = True
    if changed:
        ledger.save_state(state, root)
