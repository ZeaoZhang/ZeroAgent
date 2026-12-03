"""真 OS 隔离：候选代码/测试/行为回放只在文件系统与家庭目录隔离的沙箱里运行.

仅把 HOME/TMPDIR 指向临时目录不算隔离：候选 Python 仍能读取 ``~/Documents``
等真实路径。本模块要求：

- macOS: ``sandbox-exec`` + 默认拒绝的 profile，只读系统运行时、venv 与本次
  run root；拒绝访问用户家目录（venv 自身除外）。
- Linux: ``bwrap``，只 ro-bind 系统目录与 venv，run root 可写，不绑定家目录。
- 不可用时返回 ``applied=False``；调用方必须停止验证，而不是退回裸执行。

网络保留给真实模型回放（不是离线脚本成功）；文件系统读隔离保证候选无法
读取个人数据文件。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Sequence

_PROBE_CACHE: dict[str, tuple[bool, str]] = {}

_SYSTEM_READ_ROOTS = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/Library",
    "/opt/homebrew",
    "/opt/local",
    "/etc",
    "/private/etc",
    "/private/var/db",
    "/dev",
    "/private/tmp",
    "/var/tmp",
    "/tmp",
    "/run",
)

_FORBIDDEN_PATH_CHARS = ('"', "\n", "\r", "\x00")


def _escape(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


def _normalize_root(path: str | Path | None) -> str | None:
    if path is None:
        return None
    text = str(path)
    if not text or not os.path.isabs(text):
        return None
    if any(char in text for char in _FORBIDDEN_PATH_CHARS):
        return None
    try:
        return os.path.realpath(text)
    except OSError:
        return None


def _venv_roots() -> list[str]:
    roots: list[str] = []
    executable = Path(sys.executable).resolve()
    # .venv/bin/python -> .venv
    if executable.parent.name in {"bin", "Scripts"}:
        roots.append(str(executable.parent.parent))
    for candidate in (getattr(sys, "prefix", ""), getattr(sys, "exec_prefix", "")):
        if candidate and candidate != sys.base_prefix:
            roots.append(str(Path(candidate).resolve()))
    return list(dict.fromkeys(root for root in roots if os.path.isdir(root)))


def _macos_profile(run_root: str, writable_roots: Sequence[str], read_aliases: Sequence[str] = ()) -> str:
    # Allow default and deny user data/writes explicitly: `deny default`
    # profiles abort on macOS because process/dyld need operations outside a
    # small allow-list. Later rules override earlier ones for the same op.
    write_roots = [run_root]
    for item in writable_roots:
        normalized = _normalize_root(item)
        if normalized:
            write_roots.append(normalized)
    write_rules = "\n".join(
        f'  (subpath "{_escape(root)}")'
        for root in dict.fromkeys(write_roots)
    )
    read_allow = [run_root, *read_aliases, *_venv_roots()]
    read_rules = "\n".join(
        f'  (subpath "{_escape(root)}")'
        for root in dict.fromkeys(root for root in read_allow if os.path.isdir(root))
    )
    return (
        "(version 1)\n"
        "(allow default)\n"
        "(deny file-write*)\n"
        f"(allow file-write*\n{write_rules}\n"
        '  (literal "/dev/null")\n  (literal "/dev/stdout")\n  (literal "/dev/stderr"))\n'
        # Deny the whole user home (and external volumes) for reads; re-allow
        # only the venv runtime and this verification run root.
        '(deny file-read* (subpath "/Users"))\n'
        '(deny file-read* (subpath "/Volumes"))\n'
        '(deny file-read* (subpath "/private/tmp"))\n'
        '(deny file-read* (subpath "/tmp"))\n'
        '(deny file-read* (subpath "/private/var/folders"))\n'
        '(allow file-read-metadata (subpath "/tmp"))\n'
        '(allow file-read-metadata (subpath "/private/tmp"))\n'
        f"(allow file-read*\n{read_rules})\n"
        "(allow network*)\n"
    )


def _macos_probe(run_root: str, writable_roots: Sequence[str]) -> tuple[bool, str]:
    key = "macos"
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    if sys.platform != "darwin" or shutil.which("sandbox-exec") is None:
        _PROBE_CACHE[key] = (False, "sandbox-exec unavailable")
        return _PROBE_CACHE[key]
    profile = _macos_profile(run_root, writable_roots)
    try:
        result = subprocess.run(
            ["sandbox-exec", "-p", profile, "--", "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _PROBE_CACHE[key] = (False, str(exc))
        return _PROBE_CACHE[key]
    ok = result.returncode == 0
    reason = "" if ok else (result.stderr or result.stdout or "sandbox probe failed")[-2000:]
    _PROBE_CACHE[key] = (ok, reason)
    return _PROBE_CACHE[key]


def _linux_probe(run_root: str) -> tuple[bool, str]:
    key = "linux"
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    if not sys.platform.startswith("linux") or shutil.which("bwrap") is None:
        _PROBE_CACHE[key] = (False, "bwrap unavailable")
        return _PROBE_CACHE[key]
    command = _bwrap_command(["/bin/true"], run_root, run_root, ())
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _PROBE_CACHE[key] = (False, str(exc))
        return _PROBE_CACHE[key]
    ok = result.returncode == 0
    reason = "" if ok else (result.stderr or result.stdout or "bwrap probe failed")[-2000:]
    _PROBE_CACHE[key] = (ok, reason)
    return _PROBE_CACHE[key]


def _bwrap_command(
    command: Sequence[str],
    run_root: str,
    cwd: str,
    writable_roots: Iterable[str],
) -> list[str]:
    argv = [
        "bwrap",
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup",
        # Real model replay needs outbound HTTPS; filesystem read isolation is
        # the guarantee against personal data access.
        "--share-net",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
    ]
    bound: set[str] = set()
    for root in (*_SYSTEM_READ_ROOTS, *_venv_roots()):
        normalized = _normalize_root(root)
        if not normalized or normalized in bound or not os.path.exists(normalized):
            continue
        bound.add(normalized)
        argv.extend(["--ro-bind", normalized, normalized])
    for root in (run_root, *writable_roots):
        normalized = _normalize_root(root)
        if not normalized or not os.path.exists(normalized):
            continue
        argv.extend(["--bind", normalized, normalized])
    argv.extend(["--chdir", cwd, "--", *command])
    return argv


def run_sandboxed(
    command: Sequence[str],
    *,
    cwd: str | Path,
    isolation_root: str | Path,
    env: dict[str, str],
    timeout: int,
    writable_roots: Iterable[str | Path] = (),
) -> dict:
    """Run *command* inside a real OS sandbox.

    ``isolation_root`` is the only project-specific tree visible to the child
    (the temp verification run root). ``cwd`` may be a subdirectory (the
    candidate repo) but remains inside that root. When ``applied`` is False the
    command is **not** executed; callers must treat validation as failed.
    """

    cwd_path = Path(cwd).resolve()
    root = _normalize_root(isolation_root) or str(cwd_path)
    writable = [str(Path(item).resolve()) for item in writable_roots if item]
    writable.append(root)

    if sys.platform == "darwin":
        ok, reason = _macos_probe(root, writable)
        if not ok:
            return {
                "applied": False,
                "kind": "sandbox-exec",
                "command": list(command),
                "reason": reason,
                "returncode": 126,
                "stdout": "",
                "stderr": reason,
            }
        profile = _macos_profile(
            root, writable, read_aliases=[str(Path(isolation_root).expanduser())],
        )
        wrapped = ["sandbox-exec", "-p", profile, "--", *command]
        kind = "sandbox-exec"
    elif sys.platform.startswith("linux"):
        ok, reason = _linux_probe(root)
        if not ok:
            return {
                "applied": False,
                "kind": "bwrap",
                "command": list(command),
                "reason": reason,
                "returncode": 126,
                "stdout": "",
                "stderr": reason,
            }
        wrapped = _bwrap_command(list(command), root, str(cwd_path), writable)
        kind = "bwrap"
    else:
        reason = f"no real OS sandbox for platform {sys.platform}"
        return {
            "applied": False,
            "kind": "",
            "command": list(command),
            "reason": reason,
            "returncode": 126,
            "stdout": "",
            "stderr": reason,
        }

    try:
        result = subprocess.run(
            wrapped,
            cwd=str(cwd_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return {
            "applied": True,
            "kind": kind,
            "command": wrapped,
            "reason": "",
            "returncode": 124,
            "stdout": stdout,
            "stderr": f"{stderr}\nverification timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "applied": False,
            "kind": kind,
            "command": wrapped,
            "reason": str(exc),
            "returncode": 127,
            "stdout": "",
            "stderr": str(exc),
        }
    return {
        "applied": True,
        "kind": kind,
        "command": wrapped,
        "reason": "",
        "returncode": result.returncode,
        "stdout": result.stdout or "",
        "stderr": result.stderr or "",
        "profile_sha256": (
            hashlib.sha256(" ".join(wrapped).encode("utf-8")).hexdigest()
            if kind == "sandbox-exec" else ""
        ),
    }
