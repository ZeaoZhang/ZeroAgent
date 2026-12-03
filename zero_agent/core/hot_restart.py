"""核心代码签名、重启前校验与进程热重启.

签名只覆盖 ``zero_agent/**/*.py``：这是进程启动时真正加载进内存的代码。
assets / SOP / skill / config.yaml 不参与签名，它们由各自的读取路径生效。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn, Optional


def _default_root() -> Path:
    """Return the package directory whose modules define the running process."""

    return Path(__file__).resolve().parents[1]


def _signature_files(root: Path) -> list[Path]:
    """Return all core Python files under *root* in stable order."""

    files = [
        path
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    ]
    return sorted(files)


def _compute_core_signature(root: Optional[Path] = None) -> str:
    """Hash every core module's path, mtime and size.

    用 ``os.scandir`` 一次遍历：目录项自带 stat，避免 ``rglob`` + ``Path.stat``
    的二次系统调用。该函数每个 turn 边界都要跑一次，成本直接叠在每次交互上。
    """
    base = (root or _default_root()).resolve()
    rows: list[str] = []
    stack: list[str] = [str(base)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir():
                    if entry.name != "__pycache__":
                        stack.append(entry.path)
                    continue
                if not entry.name.endswith(".py"):
                    continue
                stat = entry.stat()
            except OSError:
                continue
            path = Path(entry.path)
            try:
                relative = path.relative_to(base)
            except ValueError:
                relative = path
            rows.append(f"{relative}|{stat.st_mtime_ns}|{stat.st_size}")
    return hashlib.sha256("\n".join(sorted(rows)).encode("utf-8")).hexdigest()


# 进程导入时采样一次：这是「当前进程实际加载的代码」基线。
# 不能在每个 ZeroAgent 构造时重新采样，否则会错过启动后发生的文件变化。
_PROCESS_SIGNATURE = _compute_core_signature()


def core_signature(root: Optional[Path] = None) -> str:
    """Return the current on-disk core signature."""

    return _compute_core_signature(root)


def process_signature() -> str:
    """Return the core signature captured when this process imported the module."""

    return _PROCESS_SIGNATURE


def file_signature(path: Optional[Path]) -> str:
    """Return a cheap change signature for one file (``missing`` when absent)."""

    if path is None:
        return "missing"
    try:
        stat = Path(path).stat()
    except OSError:
        return "missing"
    return hashlib.sha256(
        f"{stat.st_mtime_ns}:{stat.st_size}".encode("utf-8"),
    ).hexdigest()


def validate_core(
    root: Optional[Path] = None,
    *,
    candidate_home: Optional[Path | str] = None,
) -> tuple[bool, str]:
    """Validate that the changed core code can be imported before restarting.

    Layers: an unverified-candidate guard (activation boundary), ``compile()``
    for every module, then an import smoke test in a short-lived subprocess.

    The guard blocks a restart when a staged core candidate's bytes were copied
    into live ``zero_agent`` without going through ``python -m zero_agent.release
    release``. It only compares content hashes, so an intentional developer edit
    is untouched unless it is byte-identical to an unreleased candidate.

    Args:
        root: 包目录；默认当前 ``zero_agent`` 包.
        candidate_home: 候选存储的扩展 home；默认从 ``ZA_RELEASE_HOME`` 与
            ``config.yaml`` 推断.

    Returns:
        ``(True, "")`` 或 ``(False, 人类可读错误)``.
    """
    base = (root or _default_root()).resolve()
    # 生效边界：未验证候选内容不能借核心热重启进入 live。只在 live 包或
    # 调用方显式给出 candidate_home 时检查，避免临时校验目录误扫用户家目录。
    if candidate_home is not None or base == _default_root().resolve():
        from zero_agent.release.guard import unverified_core_change

        project_root = base.parent if base == _default_root().resolve() else None
        error = unverified_core_change(
            base,
            candidate_home=candidate_home,
            project_root_path=project_root,
        )
        if error:
            return False, error
    for path in _signature_files(base):
        try:
            source = path.read_text(encoding="utf-8")
            compile(source, str(path), "exec")
        except SyntaxError as exc:
            return False, f"{path}:{exc.lineno}: {exc.msg}"
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"{path}: {exc}"
    # 必须覆盖「进程真正会加载、且启动后不会再被 import 校验」的模块：
    # core.agent 对 extensions.runtime 是延迟导入，只导入 core.agent 的
    # 冒烟测试会漏掉扩展模块里的 ImportError，热重启后新进程才崩。
    smoke_imports = ", ".join((
        "zero_agent",
        "zero_agent.core.agent",
        "zero_agent.core.loop",
        "zero_agent.extensions.runtime",
        "zero_agent.extensions.context",
        "zero_agent.runners.cli",
    ))
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import {smoke_imports}",
            ],
            cwd=str(base.parent),
            env={
                **os.environ,
                "PYTHONPATH": str(base.parent),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()[-2000:]
        return False, tail or f"import check exited with {result.returncode}"
    return True, ""


def _startup_activation_guard() -> None:
    """Abort start-up when unverified assistant core bytes are live.

    The candidate store lives outside discovery, so normal start-up never loads
    it. This guard catches the bypass where assistant tool writes (or a manual
    copy of staged bytes) already replaced live core before this process
    imported the modules.
    """

    try:
        from zero_agent.release.guard import unverified_core_change
    except Exception:  # noqa: BLE001 - 发布模块不可用时保持原有启动行为
        return
    error = unverified_core_change(_default_root())
    if error:
        raise RuntimeError(
            "refusing to start with unverified self-modification: " + error
        )


_startup_activation_guard()


def _desktop_fallback_module() -> str:
    """Return the module entry used when no argv fallback is available."""

    main_module = sys.modules.get("__main__")
    filename = getattr(main_module, "__file__", "") or ""
    if Path(filename).name == "desktop_bridge.py":
        return "zero_agent.frontends.desktop_bridge"
    return "zero_agent.runners.cli"


def _restart_argv() -> list[str]:
    """Build the argv used to re-exec the current process.

    Order: the interpreter's original argv (keeps ``-m pkg`` / console-script
    arguments), then this process's argv, then a module fallback.
    """
    orig_argv = list(getattr(sys, "orig_argv", None) or [])
    if orig_argv and Path(orig_argv[0]).name.startswith("python"):
        return [sys.executable, *orig_argv[1:]]
    if sys.argv:
        return [sys.executable, *sys.argv]
    return [sys.executable, "-m", _desktop_fallback_module()]


def clear_bytecode_cache(root: Optional[Path] = None) -> None:
    """Remove core ``__pycache__`` directories before a re-exec.

    CPython validates a cached ``.pyc`` by source mtime (second precision) and
    size. An edit within the same second that keeps the size would otherwise
    make the restarted process load stale bytecode even though the signature
    changed.
    """

    base = (root or _default_root()).resolve()
    for cache_dir in base.rglob("__pycache__"):
        shutil.rmtree(cache_dir, ignore_errors=True)


def restart_process() -> NoReturn:
    """Replace the current process with a fresh interpreter (POSIX exec).

    Callers set ``ZA_RESUME_CHECKPOINT`` / ``ZA_HOT_RESTART`` before calling.
    """
    clear_bytecode_cache()
    argv = _restart_argv()
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        sys.stderr.flush()
    except Exception:
        pass
    if os.name == "posix":
        os.execv(argv[0], argv)
        raise RuntimeError("os.execv returned")
    subprocess.Popen(
        argv,
        env=os.environ.copy(),
        close_fds=True,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
    )
    os._exit(0)
