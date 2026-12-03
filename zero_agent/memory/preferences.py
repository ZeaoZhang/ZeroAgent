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
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable, Optional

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


class PreferenceStore:
    """SQLite 偏好规则表；所有写操作在 ``BEGIN IMMEDIATE`` 中做 CAS."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)
        self._schema_ready = True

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
        scope_name, pid, kind, token = normalize_scope(scope, project_id, task_kind)
        key_text = normalize_key(key)
        value_text = normalize_value(value)
        source_text = normalize_source(source)
        timestamp = time.time() if now is None else float(now)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision FROM preferences "
                "WHERE scope = ? AND project_id = ? AND task_kind = ? AND key = ?",
                (scope_name, pid, kind, key_text),
            ).fetchone()
            current_revision = None if row is None else int(row["revision"])
            _check_expected(token, key_text, expected_revision, current_revision)
            revision = _next_counter(conn, "revision_seq")
            conn.execute(
                "INSERT INTO preferences "
                "(scope, project_id, task_kind, key, value, revision, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope, project_id, task_kind, key) DO UPDATE SET "
                "value = excluded.value, revision = excluded.revision, "
                "source = excluded.source, updated_at = excluded.updated_at",
                (
                    scope_name, pid, kind, key_text, value_text,
                    revision, source_text, timestamp,
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        return Preference(
            scope=scope_name,
            project_id=pid,
            task_kind=kind,
            key=key_text,
            value=value_text,
            revision=revision,
            source=source_text,
            updated_at=timestamp,
        )

    def withdraw(
        self,
        *,
        scope: str,
        project_id: str,
        task_kind: str,
        key: str,
        expected_revision: Optional[int] = None,
    ) -> Preference:
        scope_name, pid, kind, token = normalize_scope(scope, project_id, task_kind)
        key_text = normalize_key(key)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value, revision, source, updated_at FROM preferences "
                "WHERE scope = ? AND project_id = ? AND task_kind = ? AND key = ?",
                (scope_name, pid, kind, key_text),
            ).fetchone()
            if row is None:
                raise PreferenceNotFound(token, key_text)
            current_revision = int(row["revision"])
            _check_expected(token, key_text, expected_revision, current_revision)
            conn.execute(
                "DELETE FROM preferences "
                "WHERE scope = ? AND project_id = ? AND task_kind = ? AND key = ?",
                (scope_name, pid, kind, key_text),
            )
            conn.commit()
            removed = Preference(
                scope=scope_name,
                project_id=pid,
                task_kind=kind,
                key=key_text,
                value=str(row["value"]),
                revision=current_revision,
                source=str(row["source"]),
                updated_at=float(row["updated_at"]),
            )
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        return removed

    def withdraw_scope(
        self,
        *,
        scope: str,
        project_id: str,
        task_kind: str,
        keep: Iterable[str] = (),
    ) -> list[Preference]:
        """Remove every rule in one exact scope except explicitly kept keys.

        A user correction often creates several rules (for example a grouping
        rule and its category list). Withdrawing "that exception" must remove
        the whole set in one transaction, not only the rule the model recalls.
        """
        scope_name, pid, kind, token = normalize_scope(scope, project_id, task_kind)
        kept = {normalize_key(key) for key in keep}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT scope, project_id, task_kind, key, value, revision, source, updated_at "
                "FROM preferences WHERE scope = ? AND project_id = ? AND task_kind = ?",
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
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        return removed

    # ——— profile revision ledger ———
    def read_counter(self, name: str) -> int:
        if not os.path.exists(self.path):
            return 0
        self.ensure_schema()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (name,),
            ).fetchone()
        return 0 if row is None else int(row["value"])

    def bump_counter(self, name: str) -> int:
        self.ensure_schema()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            value = _next_counter(conn, name)
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        return value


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
