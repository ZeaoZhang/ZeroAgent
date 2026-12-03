"""发布与回退：在通过隔离校验后原子替换 live 文件，保留上一版备份.

关键约束：

- ``release`` 每次都重新执行 :func:`verify.verify_candidate`，不接受外部
  传入的通过标志；``full`` 权限模式不会跳过这一层。
- 应用前比对每个目标的 live 哈希与候选记录中的基础哈希。基础已变化时
  拒绝覆盖，用户/开发者的并发编辑被保留。
- 只有全部目标写入成功才把记录标成 ``released``；失败立即从备份恢复。
- ``rollback`` 只在 live 仍等于已发布内容时恢复备份，否则拒绝覆盖。
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from pathlib import Path
from typing import Any

from zero_agent.release.store import (
    CandidateError,
    CandidateRecord,
    CandidateStore,
    _write_json,
    base_fingerprint,
    file_sha256,
    refresh_candidate_hash,
)
from zero_agent.release.verify import (
    DEFAULT_TIMEOUT,
    VerificationResult,
    assert_current_verification,
    verify_candidate,
)


def _live_hash(path: Path) -> str:
    return file_sha256(path)


def _target_path(target: dict[str, Any]) -> Path:
    return Path(str(target.get("path", "")))


def _check_base_unchanged(record: CandidateRecord) -> list[str]:
    """Return conflicts when a live target no longer matches its base state."""

    conflicts: list[str] = []
    for target in record.targets:
        path = _target_path(target)
        base = str(target.get("base_sha256") or "")
        content = str(target.get("content_sha256") or "")
        missing = bool(target.get("missing"))
        current = _live_hash(path)
        if missing:
            if path.exists() and current != content:
                conflicts.append(f"{path}: existed with different content")
            continue
        if not path.exists():
            conflicts.append(f"{path}: missing (base changed)")
        elif current == content:
            # Already applied manually; treat as idempotent.
            continue
        elif current != base:
            conflicts.append(f"{path}: base hash changed")
    return conflicts


def _backup_path(record: CandidateRecord) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    return record.directory / "backups" / f"{stamp}-{os.getpid()}"


def _write_backup(record: CandidateRecord, backup: Path) -> dict[str, Any]:
    """Snapshot every pre-existing live target before applying."""

    files = backup / "files"
    files.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for target in record.targets:
        path = _target_path(target)
        # If the recorded base was missing, rollback must remove the file even
        # when it was already copied live manually before release.
        existed = path.is_file() and not bool(target.get("missing"))
        try:
            live_mode = stat.S_IMODE(path.stat().st_mode) if existed else int(target.get("mode") or 0o644)
        except OSError:
            live_mode = int(target.get("mode") or 0o644)
        entry = {
            "path": str(path),
            "stage": str(target.get("stage", "")),
            "existed": existed,
            "sha256": _live_hash(path) if existed else "",
            "base_sha256": target.get("base_sha256") or "",
            "released_sha256": target.get("content_sha256") or "",
            "mode": live_mode,
        }
        if existed:
            destination = files / str(target.get("stage", ""))
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        entries.append(entry)
    manifest = {
        "schema": 1,
        "candidate_id": record.id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "entries": entries,
    }
    _write_json(backup / "backup.json", manifest)
    return manifest


def _atomic_replace(target: Path, data: bytes, mode: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.release-{os.getpid()}-{time.time_ns()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _restore_from_backup(record: CandidateRecord, backup_manifest: dict[str, Any]) -> None:
    """Restore targets recorded by :func:`_write_backup`."""

    backup_dir = Path(str(backup_manifest.get("_backup_dir", "")))
    files = backup_dir / "files"
    for entry in backup_manifest.get("entries") or []:
        target = Path(str(entry["path"]))
        if entry.get("existed"):
            source = files / str(entry["stage"])
            if not source.is_file():
                raise CandidateError(f"backup file missing for {target}")
            _atomic_replace(target, source.read_bytes(), int(entry.get("mode") or 0o644))
        else:
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise CandidateError(f"cannot remove newly created {target}: {exc}") from exc


def release_candidate(
    store: CandidateStore,
    record_id: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
) -> VerificationResult:
    """Verify from scratch and, only if everything passes, apply the candidate.

    The returned ``VerificationResult`` is the fresh verification performed by
    this call. Verification failure, stale base, or a post-write hash mismatch
    raises :class:`CandidateError` and leaves live files unchanged.

    This public entry point accepts no verifier/replay substitution; tests must
    monkeypatch (pytest-only) instead of exposing a fake-pass parameter.
    """

    record = store.get(record_id)
    if record.status == "released":
        raise CandidateError("candidate is already released")
    if record.status == "rolled_back":
        raise CandidateError("rolled-back candidates cannot be re-released")

    result = verify_candidate(store, record.id, timeout=timeout)
    if not result.passed:
        detail = "; ".join(result.errors) or "verification failed"
        raise CandidateError(f"release blocked: {detail}")

    record = store.get(record.id)
    assert_current_verification(record)
    fresh_hash = refresh_candidate_hash(record)
    if fresh_hash != record.candidate_sha256:
        raise CandidateError("candidate changed after verification")

    conflicts = _check_base_unchanged(record)
    if conflicts:
        raise CandidateError("release blocked; live base changed: " + "; ".join(conflicts))

    backup = _backup_path(record)
    backup_manifest = _write_backup(record, backup)
    backup_manifest["_backup_dir"] = str(backup)

    applied: list[dict[str, Any]] = []
    try:
        for target in record.targets:
            path = _target_path(target)
            stage = record.directory / "stage" / str(target.get("stage", ""))
            if not stage.is_file():
                raise CandidateError(f"staged file missing: {stage}")
            data = stage.read_bytes()
            _atomic_replace(path, data, int(target.get("mode") or 0o644))
            applied.append(target)
            if _live_hash(path) != target.get("content_sha256"):
                raise CandidateError(f"post-write hash mismatch: {path}")
        # Re-check every target after all writes, not just the last one.
        for target in record.targets:
            path = _target_path(target)
            if _live_hash(path) != target.get("content_sha256"):
                raise CandidateError(f"post-write hash mismatch: {path}")
    except Exception:
        # Best-effort rollback to the exact pre-release bytes.
        try:
            _restore_from_backup(record, backup_manifest)
        except Exception:  # noqa: BLE001 - preserve the original failure
            pass
        raise

    record = store.get(record.id)
    record.status = "released"
    record.release = {
        "released_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "backup_dir": str(backup),
        "base_fingerprint": base_fingerprint(record),
        "verification_sha256": file_sha256(record.directory / "verification.json"),
        "applied": [
            {
                "path": str(_target_path(target)),
                "sha256": target.get("content_sha256"),
            }
            for target in record.targets
        ],
    }
    store.save(record)
    return result


def rollback_candidate(
    store: CandidateStore,
    record_id: str,
) -> CandidateRecord:
    """Restore the last-good backup for a released candidate.

    Refuses when any live target no longer equals the released content, which
    means a user/developer edited it after release. Their work is preserved.
    """

    record = store.get(record_id)
    if record.status != "released":
        raise CandidateError("only released candidates can be rolled back")
    backup_dir = Path(str((record.release or {}).get("backup_dir") or ""))
    backup_manifest_path = backup_dir / "backup.json"
    if not backup_manifest_path.is_file():
        raise CandidateError(f"last-good backup not found: {backup_manifest_path}")
    import json

    backup_manifest = json.loads(backup_manifest_path.read_text(encoding="utf-8"))
    backup_manifest["_backup_dir"] = str(backup_dir)

    conflicts: list[str] = []
    for target in record.targets:
        path = _target_path(target)
        current = _live_hash(path)
        if current != target.get("content_sha256"):
            conflicts.append(f"{path}: live content differs from released content")
    if conflicts:
        raise CandidateError(
            "rollback blocked; live files changed after release: " + "; ".join(conflicts)
        )

    _restore_from_backup(record, backup_manifest)
    for entry in backup_manifest.get("entries") or []:
        path = Path(str(entry["path"]))
        expected = entry.get("sha256") if entry.get("existed") else ""
        if _live_hash(path) != expected:
            raise CandidateError(f"rollback verification failed: {path}")

    record = store.get(record.id)
    record.status = "rolled_back"
    record.rollback = {
        "rolled_back_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "backup_dir": str(backup_dir),
        "base_fingerprint": base_fingerprint(record),
    }
    store.save(record)
    return record
