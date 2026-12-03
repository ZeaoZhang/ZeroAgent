"""Observe declared outputs around a producing tool and check them at delivery."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path


def normalize_paths(paths: tuple[str, ...] | list[str], workspace: str) -> tuple[str, ...]:
    """Resolve and deduplicate output paths before a task starts."""
    if not isinstance(paths, (list, tuple)):
        raise ValueError("Expected artifact paths must be an array")
    result = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip() or '\0' in raw:
            raise ValueError("Expected a nonempty artifact path")
        path = os.path.abspath(os.path.join(workspace, os.path.expanduser(raw)))
        if path not in result:
            result.append(path)
    return tuple(result)


def fingerprint(path: str, *, check_format: bool = False) -> str | None:
    """Hash a regular file. Opening a FIFO must never suspend an agent turn."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            if check_format:
                if not os.fstat(stream.fileno()).st_size:
                    return None
                suffix = Path(path).suffix.lower()
                if suffix == '.json':
                    json.load(stream)
                elif suffix in {'.md', '.txt', '.csv'}:
                    has_content = False
                    for line in stream:
                        if line.decode('utf-8').strip():
                            has_content = True
                    if not has_content:
                        return None
                stream.seek(0)
            return hashlib.file_digest(stream, 'sha256').hexdigest()
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None


def changed_outputs(before: dict[str, str | None]) -> dict[str, str]:
    changed = {}
    for path, original in before.items():
        current = fingerprint(path)
        if current and current != original:
            changed[path] = current
    return changed
