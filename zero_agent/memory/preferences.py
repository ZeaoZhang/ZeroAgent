"""作用域偏好规则存储.

作用域偏好是用户明确纠正后需要长期执行的规则，例如::

    project:A + task:weekly_report / weekly_report.group_by = risk

它们和 ``user_profile.md`` 中的自由文本是两套东西：

* 本模块的 SQLite 表按作用域和 ``key`` 定位一条现行规则。作用域支持
  ``global``、``project``、``task``、``project_task``（项目 + 任务类型的
  交集）。同一 key 命中多条时按
  ``project_task > project > task > global`` 取最具体的一条。
* ``user_profile.md`` 仍是用户自由文本，原样保留，不做自动解析。作用域
  不明的旧条目不会被猜成项目规则。

修订号来自数据库内单调递增的序列，删除后重建也不会复用旧修订号，因此
过期客户端拿着旧修订号更新或撤回一定得到冲突，不能静默覆盖。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional

from zero_agent.memory import journal

_SCOPES = ("global", "project", "task", "project_task")
_SCOPE_ALIASES = {
    "project_task": "project_task",
    "project+task": "project_task",
    "project-task": "project_task",
}
# 越具体越优先；同一 key 只注入优先级最高的一条。
_PRECEDENCE = {"global": 0, "task": 1, "project": 2, "project_task": 3}
_MAX_ID = 200
_MAX_KEY = 200
_MAX_VALUE = 4096
_MAX_SOURCE = 512

_SCHEMA = """
CREATE TABLE IF NOT EXISTS preferences (
    scope TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    task_kind TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    revision INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (scope, project_id, task_kind, key)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta (key, value) VALUES ('revision_seq', 0);
INSERT OR IGNORE INTO meta (key, value) VALUES ('profile_seq', 0);
UPDATE meta
   SET value = (SELECT COALESCE(MAX(revision), 0) FROM preferences)
 WHERE key = 'revision_seq'
   AND value < (SELECT COALESCE(MAX(revision), 0) FROM preferences);
"""


class PreferenceError(ValueError):
    """偏好输入无效."""


class PreferenceConflict(PreferenceError):
    """调用方持有的修订号已过期，不能静默覆盖."""

    def __init__(
        self,
        scope_token: str,
        key: str,
        expected_revision: Optional[int],
        actual_revision: Optional[int],
    ) -> None:
        self.scope_token = scope_token
        self.key = key
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        expected = "absent" if expected_revision == 0 else str(expected_revision)
        actual = "missing" if actual_revision is None else str(actual_revision)
        super().__init__(
            f"preference conflict for {scope_token}/{key}: "
            f"expected revision {expected}, current is {actual}"
        )


class PreferenceNotFound(PreferenceError):
    """撤回的规则不存在."""

    def __init__(self, scope_token: str, key: str) -> None:
        self.scope_token = scope_token
        self.key = key
        super().__init__(f"preference not found: {scope_token}/{key}")


@dataclass(frozen=True)
class Preference:
    """一条现行偏好规则."""

    scope: str
    project_id: str
    task_kind: str
    key: str
    value: str
    revision: int
    source: str = ""
    updated_at: float = 0.0

    @property
    def scope_token(self) -> str:
        if self.scope == "global":
            return "global"
        if self.scope == "project":
            return f"project:{self.project_id}"
        if self.scope == "task":
            return f"task:{self.task_kind}"
        return f"project:{self.project_id}+task:{self.task_kind}"

    def to_dict(self) -> dict:
        return {
            "scope": self.scope,
            "scope_token": self.scope_token,
            "project_id": self.project_id,
            "task_kind": self.task_kind,
            "key": self.key,
            "value": self.value,
            "revision": self.revision,
            "source": self.source,
            "updated_at": self.updated_at,
        }


def _normalize_id(value: str, label: str) -> str:
    text = (value or "").strip()
    if not text:
        raise PreferenceError(f"{label} is required")
    if len(text) > _MAX_ID:
        raise PreferenceError(f"{label} exceeds {_MAX_ID} characters")
    if any(ch in text for ch in "\x00\n\r"):
        raise PreferenceError(f"{label} must not contain NUL or newlines")
    return text


def normalize_scope(
    scope: str,
    project_id: str = "",
    task_kind: str = "",
) -> tuple[str, str, str, str]:
    """校验作用域并返回 ``(scope, project_id, task_kind, token)``."""
    raw = (scope or "global").strip().lower()
    normalized = _SCOPE_ALIASES.get(raw, raw)
    if normalized not in _SCOPES:
        raise PreferenceError(
            "unknown scope: "
            f"{scope!r} (expected one of {', '.join(_SCOPES)})"
        )
    project = (project_id or "").strip()
    task = (task_kind or "").strip()
    if normalized == "global":
        if project or task:
            raise PreferenceError("global scope does not take project_id/task_kind")
        return "global", "", "", "global"
    if normalized == "project":
        if task:
            raise PreferenceError("project scope does not take task_kind")
        pid = _normalize_id(project, "project_id")
        return "project", pid, "", f"project:{pid}"
    if normalized == "task":
        if project:
            raise PreferenceError("task scope does not take project_id")
        kind = _normalize_id(task, "task_kind")
        return "task", "", kind, f"task:{kind}"
    pid = _normalize_id(project, "project_id")
    kind = _normalize_id(task, "task_kind")
    return "project_task", pid, kind, f"project:{pid}+task:{kind}"


def normalize_key(key: str) -> str:
    text = (key or "").strip()
    if not text:
        raise PreferenceError("key is required")
    if len(text) > _MAX_KEY:
        raise PreferenceError(f"key exceeds {_MAX_KEY} characters")
    if any(ch in text for ch in "\x00\n\r"):
        raise PreferenceError("key must not contain NUL or newlines")
    return text


def normalize_value(value: str) -> str:
    if not isinstance(value, str):
        raise PreferenceError("value must be a string")
    if "\x00" in value:
        raise PreferenceError("value must not contain NUL")
    text = value.strip()
    if not text:
        raise PreferenceError("value is required")
    if len(text.encode("utf-8")) > _MAX_VALUE:
        raise PreferenceError(f"value exceeds {_MAX_VALUE} bytes")
    return text


def normalize_source(source: str) -> str:
    if not isinstance(source, str):
        return ""
    text = source.strip()
    if len(text) > _MAX_SOURCE:
        text = text[:_MAX_SOURCE]
    return text.replace("\x00", "")


_MODE_LOCK = threading.Lock()


def _restrict_storage(path: str, *, create: bool = False) -> None:
    # Opening and closing a DB descriptor here could release POSIX record
    # locks held by a SQLite connection elsewhere in this process.
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            return
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("preferences storage must be a regular unlinked file")
    if os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600:
        os.chmod(path, 0o600, follow_symlinks=False)
    elif os.name == "nt":
        from zero_agent.memory._windows_privacy import require_private_acl

        require_private_acl(path)


def _open_private(path: str, flags: int) -> int:
    if os.path.islink(path):
        raise ValueError("preferences storage must not be a symlink")
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("preferences storage must be a regular unlinked file")
        if os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


class PreferenceStore:
    """SQLite 偏好规则表；所有写操作在 ``BEGIN IMMEDIATE`` 中做 CAS."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with _MODE_LOCK:
            if os.name == "nt":
                from zero_agent.memory._windows_privacy import require_private_acl

                require_private_acl(os.path.dirname(self.path), directory=True)
            _restrict_storage(self.path, create=True)
            for suffix in ("-journal", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    _restrict_storage(self.path + suffix)
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SCHEMA + journal.SCHEMA)
        self._schema_ready = True

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize all memory writers, including other processes and managers."""
        self.ensure_schema()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @contextlib.contextmanager
    def file_lock(self) -> Iterator[None]:
        """Exclude memory file writers without opening or modifying SQLite."""
        root = Path(self.path).parent
        root.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            from zero_agent.memory._windows_privacy import require_private_acl

            require_private_acl(str(root), directory=True)
        lock_path = str(root / ".memory-edits.lock")
        lock = _open_private(lock_path, os.O_RDWR | os.O_CREAT)
        try:
            if os.name == "nt":
                require_private_acl(lock_path)
                import msvcrt

                msvcrt.locking(lock, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock)

    @contextlib.contextmanager
    def file_transaction(self) -> Iterator[sqlite3.Connection]:
        """Keep other file writers out between the prepare and finalize commits."""
        root = Path(self.path).parent
        with self.file_lock(), self.transaction() as conn:
            journal.recover(conn, root)
            yield conn

    @contextlib.contextmanager
    def _open_history(self) -> Iterator[sqlite3.Connection]:
        path = Path(self.path)
        for suffix in ("", "-wal", "-shm", "-journal"):
            item = Path(str(path) + suffix)
            try:
                info = item.lstat()
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("preferences storage must be a regular unlinked file")
        # SQLite's read-only mode can create WAL/SHM files in a writable
        # directory. Use it only for a live WAL with its shared index present.
        # Immutable readers can read an orphaned WAL using an in-memory index.
        live_wal = Path(self.path + "-wal").exists() and Path(self.path + "-shm").exists()
        rollback_journal = Path(self.path + "-journal").exists()
        # When the WAL is present but its index is absent, an immutable open
        # uses SQLite's private read-only recovery instead of creating files.
        uri = path.as_uri() + ("?mode=ro" if live_wal or rollback_journal else "?mode=ro&immutable=1")
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def read_history(self, limit: int) -> list[dict]:
        """Read the published journal without initialization or recovery."""
        path = Path(self.path)
        if not os.path.lexists(path):
            return []
        with self._open_history() as conn, conn:
            conn.execute("BEGIN")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_changes'",
            ).fetchone() is None:
                return []
            rows = journal.history(conn, limit)
            pending = (
                {row[0] for row in conn.execute("SELECT target FROM memory_pending")}
                if journal.has_pending_edits(conn) else set()
            )
            for row in rows:
                target = row["path"]
                if row["undoable"] and target in journal.FILES:
                    try:
                        row["undoable"] = (
                            target not in pending and journal.read_file(path.parent / target) == row["after"]
                        )
                    except (ValueError, OSError):
                        row["undoable"] = False
            return rows

    def _rows(self, where: str = "", params: Iterable = ()) -> list[Preference]:
        if not os.path.exists(self.path):
            return []
        self.ensure_schema()
        with contextlib.closing(self._connect()) as conn:
            sql = (
                "SELECT scope, project_id, task_kind, key, value, revision, "
                "source, updated_at FROM preferences"
            )
            if where:
                sql += f" WHERE {where}"
            sql += " ORDER BY scope, project_id, task_kind, key"
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_preference(row) for row in rows]

    def list(self) -> list[Preference]:
        return self._rows()

    def get(
        self, scope: str, project_id: str, task_kind: str, key: str,
    ) -> Optional[Preference]:
        rows = self._rows(
            "scope = ? AND project_id = ? AND task_kind = ? AND key = ?",
            (scope, project_id, task_kind, key),
        )
        return rows[0] if rows else None

    def resolve(self, project_id: str = "", task_kind: str = "") -> list[Preference]:
        """返回当前项目/任务类型生效的规则，同一 key 取最具体作用域."""
        project = (project_id or "").strip()
        task = (task_kind or "").strip()
        matched: dict[str, Preference] = {}
        for pref in self.list():
            if pref.scope == "global":
                applies = True
            elif pref.scope == "project":
                applies = bool(project) and pref.project_id == project
            elif pref.scope == "task":
                applies = bool(task) and pref.task_kind == task
            else:
                applies = (
                    bool(project) and bool(task)
                    and pref.project_id == project
                    and pref.task_kind == task
                )
            if not applies:
                continue
            current = matched.get(pref.key)
            if current is None or _outranks(pref, current):
                matched[pref.key] = pref
        return [matched[key] for key in sorted(matched)]

    def set(
        self,
        *,
        scope: str,
        project_id: str,
        task_kind: str,
        key: str,
        value: str,
        expected_revision: Optional[int] = None,
        source: str = "",
        now: Optional[float] = None,
    ) -> Preference:
        scope_name, pid, kind, _ = normalize_scope(scope, project_id, task_kind)
        identity = scope_name, pid, kind, normalize_key(key)
        with self.transaction() as db:
            return self._change(
                db, identity, normalize_value(value), expected_revision,
                normalize_source(source), now=now,
            )

    def _change(
        self, conn: sqlite3.Connection, identity: tuple[str, str, str, str],
        value: str | None, expected_revision: int | None, source: str, *,
        now: float | None = None, undo: sqlite3.Row | None = None,
    ) -> Preference:
        scope_name, pid, kind, key_text = identity
        token = normalize_scope(scope_name, pid, kind)[3]
        row = conn.execute(
            "SELECT * FROM preferences WHERE scope = ? AND project_id = ? "
            "AND task_kind = ? AND key = ?", identity,
        ).fetchone()
        previous = _row_to_preference(row) if row else None
        current = previous.value if previous else None
        if undo is not None and current != undo["after"]:
            raise ValueError("preference conflict: current value changed")
        if value is None and not previous:
            raise PreferenceNotFound(token, key_text)
        _check_expected(token, key_text, expected_revision, previous.revision if previous else None)
        if value is None:
            conn.execute(
                "DELETE FROM preferences WHERE scope = ? AND project_id = ? "
                "AND task_kind = ? AND key = ?", identity,
            )
            result = previous
            revision = 0
        else:
            timestamp = time.time() if now is None else float(now)
            revision = _next_counter(conn, "revision_seq")
            source_text = undo["previous_source"] if undo is not None else source
            conn.execute(
                "INSERT INTO preferences "
                "(scope, project_id, task_kind, key, value, revision, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope, project_id, task_kind, key) DO UPDATE SET "
                "value = excluded.value, revision = excluded.revision, "
                "source = excluded.source, updated_at = excluded.updated_at",
                (*identity, value, revision, source_text, timestamp),
            )
            result = Preference(*identity, value, revision, source_text, timestamp)
        task_id = undo["task_id"] if undo is not None else _source_task(source)
        journal.record(
            conn, json.dumps(identity, ensure_ascii=False), f"preference:{token}/{key_text}",
            current, value, source, task_id, revision=revision,
            previous_source=previous.source if previous else "",
        )
        return result

    def undo(self, db: sqlite3.Connection, change: sqlite3.Row) -> None:
        """Restore a checked journal head in the caller's write transaction."""
        scope, project, task, key = json.loads(change["target"])
        self._change(db, (scope, project, task, key), change["before"],
                     change["revision"], "undo", undo=change)

    def withdraw(
        self,
        *,
        scope: str,
        project_id: str,
        task_kind: str,
        key: str,
        expected_revision: Optional[int] = None,
        source: str = "desktop",
    ) -> Preference:
        scope_name, pid, kind, _ = normalize_scope(scope, project_id, task_kind)
        identity = scope_name, pid, kind, normalize_key(key)
        with self.transaction() as db:
            return self._change(db, identity, None, expected_revision, normalize_source(source))

    def withdraw_scope(
        self,
        *,
        scope: str,
        project_id: str,
        task_kind: str,
        keep: Iterable[str] = (),
        source: str = "desktop",
    ) -> list[Preference]:
        """Remove every rule in one exact scope except explicitly kept keys.

        A user correction often creates several rules (for example a grouping
        rule and its category list). Withdrawing "that exception" must remove
        the whole set in one transaction, not only the rule the model recalls.
        """
        scope_name, pid, kind, token = normalize_scope(scope, project_id, task_kind)
        kept = {normalize_key(key) for key in keep}
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT scope, project_id, task_kind, key, value, revision, source, updated_at "
                "FROM preferences WHERE scope = ? AND project_id = ? AND task_kind = ? ORDER BY key",
                (scope_name, pid, kind),
            ).fetchall()
            removed = [_row_to_preference(row) for row in rows if row["key"] not in kept]
            if not removed:
                raise PreferenceNotFound(token, "*")
            conn.executemany(
                "DELETE FROM preferences WHERE scope = ? AND project_id = ? "
                "AND task_kind = ? AND key = ?",
                [(scope_name, pid, kind, pref.key) for pref in removed],
            )
            for pref in removed:
                identity = (scope_name, pid, kind, pref.key)
                journal.record(
                    conn, json.dumps(identity, ensure_ascii=False), f"preference:{token}/{pref.key}",
                    pref.value, None, source, _source_task(source), revision=0,
                    previous_source=pref.source,
                )
        return removed


def _source_task(source: str) -> str:
    return source.removeprefix("agent:") if source.startswith("agent:") else ""


def _next_counter(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
    value = 1 if row is None else int(row["value"]) + 1
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (name, value),
    )
    return value


def _check_expected(
    scope_token: str,
    key: str,
    expected_revision: Optional[int],
    current_revision: Optional[int],
) -> None:
    """``None`` means "overwrite current" (agent corrections).

    ``0`` means "create only": any existing row conflicts. Any positive value
    must match exactly; a missing row means the rule was withdrawn meanwhile.
    """
    if expected_revision is None:
        return
    if expected_revision == 0:
        if current_revision is not None:
            raise PreferenceConflict(
                scope_token, key, expected_revision, current_revision,
            )
        return
    if expected_revision != current_revision:
        raise PreferenceConflict(
            scope_token, key, expected_revision, current_revision,
        )


def _outranks(candidate: Preference, current: Preference) -> bool:
    candidate_rank = _PRECEDENCE[candidate.scope]
    current_rank = _PRECEDENCE[current.scope]
    if candidate_rank != current_rank:
        return candidate_rank > current_rank
    # Same key in the same scope is impossible (primary key). Keep the
    # comparison total so resolution never depends on row order.
    return candidate.scope_token < current.scope_token


def _row_to_preference(row: sqlite3.Row) -> Preference:
    return Preference(
        scope=str(row["scope"]),
        project_id=str(row["project_id"]),
        task_kind=str(row["task_kind"]),
        key=str(row["key"]),
        value=str(row["value"]),
        revision=int(row["revision"]),
        source=str(row["source"]),
        updated_at=float(row["updated_at"]),
    )
