"""Local memory journal and crash recovery for text file edits.

Only the three real text files and scoped rules are journalled. Blank paths are
private baselines/barriers, never changes the user can retrieve or restore.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import logging
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path

PROFILE = "user_profile.md"
FILES = (PROFILE, "global_mem_insight.txt", "global_mem.txt")
_logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_changes (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    target TEXT NOT NULL,
    path TEXT NOT NULL,
    source TEXT NOT NULL,
    task_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    before TEXT,
    after TEXT,
    revision INTEGER,
    previous_source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_target ON memory_changes(target, seq);
CREATE TABLE IF NOT EXISTS memory_pending (
    target TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    before_hash TEXT,
    after_hash TEXT,
    path TEXT NOT NULL,
    source TEXT NOT NULL,
    task_id TEXT NOT NULL,
    before TEXT,
    after TEXT
);
"""

# Exclude both sides of a sensitive edit, not just the apparent credential:
# restoring a partially masked snapshot would destroy the real value.
_FIELD = (
    r"(?:api|auth|private)[ _-]?key|access[ _-]?key(?:[ _-]?id)?|client[ _-]?secret|"
    r"secret(?:[ _-]?key)?|password|passwd|passphrase|pwd|"
    r"(?:(?:api|access|refresh|auth|id|session)[ _-]?)?token|"
    r"(?:proxy-)?authorization|(?:set-)?cookie|credentials?"
)
_LOCAL_FIELD = r"凭证|密钥|口令|密码|令牌"
_FIELD_BOUNDARY = r"(?:^|(?<=[^A-Za-z0-9])|(?-i:(?<=[a-z0-9])(?=[A-Z])))"
_ASSIGNMENT = r"['\"]?[ \t]*[:：=＝][ \t]*(?:\r?\n[ \t]+)?\S"
_SECRET_FIELD = re.compile(
    rf"(?:{_FIELD_BOUNDARY}(?:{_FIELD})|{_LOCAL_FIELD}){_ASSIGNMENT}|"
    rf"(?m:^[ \t]*(?:auth|key){_ASSIGNMENT})|"
    rf"['\"](?:auth|key)['\"][ \t]*[:：=＝][ \t]*\S",
    re.IGNORECASE,
)
_FIELD_NAME = re.compile(
    rf"(?:{_FIELD_BOUNDARY}(?:{_FIELD})|{_LOCAL_FIELD}|^(?:auth|key))$", re.IGNORECASE,
)
_SECRET_VALUE = re.compile(
    r"\bbearer[ \t]+[A-Za-z0-9._~+/=-]{8,}|"
    r"://[^\s/@:]+:[^\s/@]+@|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w.-]{5,}|"
    r"\b(?:AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{35})\b|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*",
    re.IGNORECASE,
)


def sensitive(text: str | None) -> bool:
    return bool(text and ("\x00" in text or _SECRET_FIELD.search(text) or _SECRET_VALUE.search(text)))


def sensitive_field(key: str) -> bool:
    """Check an explicitly named preference field, independently of its value."""
    return sensitive(key) or bool(_FIELD_NAME.search(key))


def _private_identity(target: str, path: str) -> bool:
    return (
        sensitive(target) or sensitive(path)
        or (path.startswith("preference:") and sensitive_field(path.rsplit("/", 1)[-1]))
    )


def _snapshots(
    path: str, before: str | None, after: str | None, source: str,
) -> tuple[str, str | None, str | None, str]:
    if sensitive(after):
        return "", None, None, "excluded"
    if sensitive(before):
        return "", None, after, "baseline"
    return path, before, after, source


def _label(text: str) -> str:
    return text if re.fullmatch(r"[\w.:-]{1,128}", text) and not sensitive(text) else ""


def record(
    db: sqlite3.Connection, target: str, path: str, before: str | None,
    after: str | None, source: str, task_id: str = "", *,
    revision: int | None = None, previous_source: str = "",
) -> None:
    if _private_identity(target, path):
        return
    path, before, after, source = _snapshots(path, before, after, source)
    db.execute(
        "INSERT INTO memory_changes "
        "(id, target, path, source, task_id, created_at, before, after, revision, previous_source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, target, path, _label(source) or "user", _label(task_id),
         time.time(), before, after, revision, _label(previous_source)),
    )


def observe(db: sqlite3.Connection, name: str, text: str | None) -> None:
    """Reconcile edits outside the tools against the last observed bytes."""
    head = db.execute(
        "SELECT after, source FROM memory_changes WHERE target = ? ORDER BY seq DESC LIMIT 1",
        (name,),
    ).fetchone()
    if head is None or head["source"] == "excluded":
        if head is None or not sensitive(text):
            record(db, name, "", None, text, "baseline")
    elif head["after"] != text:
        record(db, name, name, head["after"], text, "external")


_LATEST = """NOT EXISTS (SELECT 1 FROM memory_changes AS newer
             WHERE newer.target = c.target AND newer.seq > c.seq)"""
_VISIBLE = "path != '' AND memory_private(target, path, before, after) = 0"


def _register_private_filter(db: sqlite3.Connection) -> None:
    # Apply current rules to rows created by previous versions as well.
    db.create_function(
        "memory_private", 4,
        lambda target, path, before, after: _private_identity(target, path)
        or sensitive(before) or sensitive(after),
        deterministic=True,
    )


def has_pending_edits(db: sqlite3.Connection) -> bool:
    """Inspect a memory database snapshot without migration or recovery."""
    table = db.execute(
        "SELECT type FROM sqlite_master WHERE name = 'memory_pending' COLLATE NOCASE",
    ).fetchone()
    if table is None:
        return False
    if table[0] != "table":
        raise ValueError("invalid pending memory edit table")
    return db.execute("SELECT 1 FROM memory_pending LIMIT 1").fetchone() is not None


def history(db: sqlite3.Connection, limit: int) -> list[dict]:
    _register_private_filter(db)
    rows = db.execute(
        f"SELECT id, path, source, task_id, created_at, before, after, {_LATEST} AS undoable "
        f"FROM memory_changes AS c WHERE {_VISIBLE} ORDER BY seq DESC LIMIT ?", (limit,),
    )
    return [dict(row, undoable=bool(row["undoable"])) for row in rows]


def latest(db: sqlite3.Connection, change_id: str) -> sqlite3.Row:
    _register_private_filter(db)
    row = db.execute(
        f"SELECT *, {_LATEST} AS undoable FROM memory_changes AS c WHERE id = ? AND {_VISIBLE}",
        (change_id,),
    ).fetchone()
    if row is None:
        raise ValueError("unknown change; check memory history")
    if not row["undoable"]:
        raise ValueError("memory conflict: a later edit exists; refresh history")
    return row


def read_file(path: Path) -> str | None:
    """Strict decoding and no newline conversion: undo restores exact bytes."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("memory conflict: expected a regular unlinked file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("memory conflict: expected a regular unlinked file") from exc
        raise
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("memory conflict: expected a regular unlinked file")
        return f.read().decode("utf-8")


_UNSUPPORTED = {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM}


def _move_exclusive(source: Path, target: Path, *, allow_link: bool = True) -> None:
    """Publish complete bytes without replacing a concurrent creator."""
    if os.name == "nt":
        source.rename(target)  # Windows rename fails if the destination exists.
        return
    try:
        _rename_exclusive(source, target)
    except OSError as exc:
        if not allow_link or exc.errno not in _UNSUPPORTED:
            raise
    else:
        return
    os.link(source, target, follow_symlinks=False)
    _sync_dir(target.parent)
    source.unlink()


def _rename_exclusive(source: Path, target: Path) -> None:
    # Python does not expose the POSIX platforms' no-replace rename flag.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rc = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rc = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "exclusive file move unavailable")
    if rc:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def _write_bytes(fd: int, text: str) -> None:
    with os.fdopen(fd, "wb") as f:
        f.write(text.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


def seed(db: sqlite3.Connection, path: Path, text: str) -> None:
    """Create an absent seed without overwriting a concurrent creator."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    staged = Path(name)
    try:
        _write_bytes(fd, text)
        try:
            _move_exclusive(staged, path, allow_link=False)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED:
                raise
            _seed_without_move(db, path, text)
        else:
            _sync_dir(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def _digest(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


def profile_revision(db: sqlite3.Connection, text: str | None) -> str:
    # The counter catches delete/recreate and the digest catches external edits.
    seq = db.execute("SELECT value FROM meta WHERE key='profile_seq'").fetchone()[0]
    return f"{seq}:{_digest(text) or ''}"


class _Unreadable:
    pass


_UNREADABLE = _Unreadable()


def _file_digest(path: Path) -> str | None | _Unreadable:
    try:
        return _digest(read_file(path))
    except (ValueError, OSError):
        return _UNREADABLE


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _commit_pending(db: sqlite3.Connection) -> None:
    db.commit()
    db.execute("BEGIN IMMEDIATE")


def _finish_pending(db: sqlite3.Connection, target: str) -> None:
    db.execute("DELETE FROM memory_pending WHERE target = ?", (target,))
    _commit_pending(db)


_SEED_FLAGS = (
    os.O_RDWR | os.O_APPEND | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)


def _identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _append_seed_bytes(fd: int, remaining: bytes) -> None:
    data = memoryview(remaining)
    while data:
        data = data[os.write(fd, data):]
    os.fsync(fd)


def _seed_without_move(db: sqlite3.Connection, path: Path, text: str) -> None:
    # The intent precedes even the empty file. The O_EXCL winner records its
    # inode before writing any bytes, so a replacement is never resumed.
    db.execute(
        "INSERT INTO memory_pending(target, operation, after_hash, path, source, task_id, after) "
        "VALUES (?, ?, ?, '', 'seed', '', ?)",
        (path.name, "seed-" + uuid.uuid4().hex, _digest(text), text),
    )
    _commit_pending(db)
    try:
        fd = os.open(path, _SEED_FLAGS | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        _finish_pending(db, path.name)
        raise
    try:
        identity = _identity(os.fstat(fd))
        db.execute("UPDATE memory_pending SET before_hash = ? WHERE target = ?", (identity, path.name))
        _commit_pending(db)
        _append_seed_bytes(fd, text.encode())
        _sync_dir(path.parent)
    finally:
        os.close(fd)
    _finish_pending(db, path.name)


def _settle_seed(db: sqlite3.Connection, path: Path, row: sqlite3.Row) -> None:
    identity, text = row["before_hash"], row["after"]
    if (
        (identity is not None and (not isinstance(identity, str) or not re.fullmatch(r"\d+:\d+", identity)))
        or not isinstance(text, str)
        or _digest(text) != row["after_hash"]
    ):
        raise ValueError("invalid pending memory seed")
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass  # Recreate via O_EXCL if initialization still needs this seed.
    else:
        if identity is None and stat.S_ISREG(info.st_mode) and info.st_size == 0:
            # A crash before persisting the inode is indistinguishable from
            # an editor winning O_EXCL with an empty file. Require resolution.
            raise ValueError(f"cannot identify interrupted memory seed: {path}")
        if identity == _identity(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            payload = text.encode()
            fd = os.open(path, _SEED_FLAGS)
            with os.fdopen(fd, "r+b") as handle:
                current = os.fstat(fd)
                if not os.path.samestat(info, current) or current.st_nlink != 1:
                    raise ValueError("memory conflict: file changed during seed recovery")
                prefix = handle.read(len(payload) + 1)
                if payload.startswith(prefix):
                    # Append only missing bytes. A same-inode user edit that
                    # differs from the seed, and any replacement, stays intact.
                    _append_seed_bytes(fd, payload[len(prefix):])
                    _sync_dir(path.parent)
    _finish_pending(db, path.name)


def _validate_edit_metadata(row: sqlite3.Row, target: str) -> None:
    if row["path"] not in ("", target) or any(
        not isinstance(row[key], str) for key in ("source", "task_id")
    ):
        raise ValueError("invalid pending memory edit metadata")
    for side in ("before", "after"):
        digest, text = row[f"{side}_hash"], row[side]
        if (
            digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest))
            or text is not None and (not isinstance(text, str) or _digest(text) != digest)
        ):
            raise ValueError("invalid pending memory edit metadata")


def _settle(db: sqlite3.Connection, root: Path, row: sqlite3.Row) -> tuple[bool, Path | None]:
    """Finalize a published edit, or restore the displaced file when still safe."""
    target, operation = row["target"], row["operation"]
    if (
        target not in FILES or not isinstance(operation, str)
        or not re.fullmatch(r"(?:(?:v2|seed)-)?[0-9a-f]{32}", operation)
    ):
        raise ValueError("invalid pending memory edit")
    path = root / target
    if operation.startswith("seed-"):
        _settle_seed(db, path, row)
        return False, None

    directory = root / f".memory-edit-{operation}"
    try:
        directory_info = directory.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(directory_info.st_mode) or (
            getattr(directory_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("invalid memory edit recovery directory")
    new, old, ready = directory / "new", directory / "old", directory / "ready"
    # If the process stopped between linking and unlinking, the destination
    # already has the inode. The extra link keeps read_file from accepting it.
    for side in (new, old):
        try:
            same_entry = os.path.samestat(side.lstat(), path.lstat())
        except FileNotFoundError:
            continue
        if same_entry:
            side.unlink()

    current, displaced = _file_digest(path), _file_digest(old)
    staged = os.path.lexists(new)
    same_content = current == row["after_hash"]
    if operation.startswith("v2-"):
        # The marker precedes publication, and publication consumes `new`.
        # Neither is derived from bytes an external writer can change.
        try:
            marker = ready.lstat()
        except FileNotFoundError:
            published = False
        else:
            if not stat.S_ISREG(marker.st_mode) or marker.st_nlink != 1 or marker.st_size:
                raise ValueError("invalid memory edit publication marker")
            published = not staged
            if published and row["before_hash"] is not None and displaced is None:
                raise ValueError("memory edit recovery is missing the displaced file")
    else:
        # Recover intents created by releases that did not stage a marker.
        published = not staged and (
            displaced == row["before_hash"] and displaced is not None
            or displaced is None and same_content
        )
    if not published and current is None:
        if displaced is not None:
            try:
                _move_exclusive(old, path)
            except FileExistsError:
                pass  # Retain the displaced inode if the editor reclaimed the path.
        elif row["before_hash"] is not None:
            raise ValueError("memory edit recovery is missing the displaced file")

    if published:
        if target == PROFILE:
            db.execute("UPDATE meta SET value = value + 1 WHERE key='profile_seq'")
        record(db, target, row["path"], row["before"], row["after"], row["source"], row["task_id"])
    if directory.is_dir():
        _sync_dir(directory)
        _sync_dir(root)
    _finish_pending(db, target)

    # Retain old as a durable recovery path. An editor can keep writing the
    # displaced inode even after the live path and journal have been updated.
    new.unlink(missing_ok=True)
    ready.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        directory.rmdir()
    conflict = displaced != row["before_hash"] or not published or not same_content
    preserved = old if conflict and os.path.lexists(old) else None
    return published and same_content and not conflict, preserved


def recover(db: sqlite3.Connection, root: Path) -> None:
    for row in db.execute("SELECT * FROM memory_pending").fetchall():
        if isinstance(row["operation"], str) and not row["operation"].startswith("seed-"):
            _validate_edit_metadata(row, row["target"])
        _, preserved = _settle(db, root, row)
        if preserved:
            _logger.warning("Displaced memory edit preserved at %s", preserved)


class FileEdit:
    """One read/modify/write under the memory file writer lock."""

    def __init__(self, db: sqlite3.Connection, path: Path, source: str, task_id: str):
        self.db = db
        self.path = path
        self.source = source
        self.task_id = task_id
        self.text = read_file(path)
        observe(db, path.name, self.text)

    def profile_revision(self) -> str:
        return profile_revision(self.db, self.text)

    def write(self, text: str | None) -> None:
        if self.text == text:
            return
        # Cleanup is part of the same logical edit and the same undo snapshot.
        if (
            self.source in {"agent:file_patch", "agent:file_write"}
            and text and not sensitive(text) and not sensitive(self.text)
        ):
            text, _ = organize_text(text)
            if self.text == text:
                return

        target = self.path.name
        operation = "v2-" + uuid.uuid4().hex
        root = self.path.parent
        directory = root / f".memory-edit-{operation}"
        new, old, ready = directory / "new", directory / "old", directory / "ready"
        directory.mkdir(mode=0o700)
        staged = directory / "stage"
        try:
            # Test exclusive publication on the actual volume using the
            # staged bytes, before moving a live file out of the way.
            _write_bytes(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), text or "")
            _move_exclusive(staged, new)
            _sync_dir(directory)
            _sync_dir(root)
        except OSError as exc:
            staged.unlink(missing_ok=True)
            new.unlink(missing_ok=True)
            directory.rmdir()
            if exc.errno in _UNSUPPORTED:
                raise ValueError("this volume does not support safe memory edits") from exc
            raise
        before_hash, after_hash = _digest(self.text), _digest(text)
        visible_path, before, after, source = _snapshots(target, self.text, text, self.source)
        db = self.db
        db.execute(
            "INSERT INTO memory_pending "
            "(target, operation, before_hash, after_hash, path, before, after, source, task_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (target, operation, before_hash, after_hash,
             visible_path, before, after, _label(source), _label(self.task_id)),
        )
        row = db.execute("SELECT * FROM memory_pending WHERE target = ?", (target,)).fetchone()
        _commit_pending(db)

        try:
            if self.text is not None:
                # Capture whichever inode is actually at the path at the move.
                self.path.rename(old)
                if _file_digest(old) != before_hash:
                    raise ValueError("memory conflict: file changed during edit")
            ready.touch(mode=0o600, exist_ok=False)
            _sync_dir(directory)
            _sync_dir(root)
            if text is None:
                new.unlink()
            else:
                _move_exclusive(new, self.path)
        except (OSError, ValueError) as exc:
            if isinstance(exc, OSError) and not (
                isinstance(exc, (FileExistsError, FileNotFoundError)) or exc.errno in _UNSUPPORTED
            ):
                raise
            _, preserved = _settle(db, root, row)
            message = "memory conflict: file changed during edit"
            if preserved:
                message += f"; displaced edit preserved at {preserved}"
            raise ValueError(message) from None

        published, preserved = _settle(db, root, row)
        if not published:
            message = "memory conflict: file changed during edit"
            if preserved:
                message += f"; displaced edit preserved at {preserved}"
            raise ValueError(message)
        self.text = text


def organize_text(text: str) -> tuple[str, int]:
    """Collapse exact adjacent flat bullets, never prose, tasks or fenced code."""
    lines = text.splitlines(keepends=True)
    result = []
    fence = None
    for index, line in enumerate(lines):
        candidate = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if (candidate and candidate[1][0] == fence[0] and
                    len(candidate[1]) >= len(fence) and not candidate[2].strip()):
                fence = None
        elif candidate:
            fence = candidate[1]
        elif (
            result and line.startswith(("- ", "* "))
            and not line[2:].lstrip().startswith("[")
            and result[-1].rstrip("\r\n") == line.rstrip("\r\n")
            and (index + 1 == len(lines) or not lines[index + 1].startswith((" ", "\t")))
        ):
            result[-1] = line  # Preserve a missing final newline.
            continue
        result.append(line)
    count = len(lines) - len(result)
    return ("".join(result) if count else text), count
