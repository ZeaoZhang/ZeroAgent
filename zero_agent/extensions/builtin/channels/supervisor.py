"""渠道子进程的发现、启动与停止（与 provider 无关）.

本模块只做进程生命周期：入口脚本与模块名全部从 :mod:`registry` 的声明派生，
不认识任何具体渠道。渠道子进程仍以「独立脚本」方式启动（与旧
``frontends/desktop_commands.py`` 行为一致），因此保留 command line 匹配，
避免把同名的其它 Python 进程误判成本系统的渠道。

它不 import 配置层：是否需要凭据由 :mod:`service` 决定，进程层只回答「脚本在
不在、起没起来」。这样 S4 搬迁 provider 时只改 :func:`channel_script` 一处。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Tuple

from zero_agent.extensions.builtin.channels.spec import ChannelSpec

__all__ = [
    "channel_script",
    "channel_module_name",
    "channel_service_name",
    "start_lock",
    "running_channels",
    "start_channel_process",
    "stop_channel_process",
]

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_PACKAGE_ROOT = _PROJECT_ROOT / "zero_agent"

_START_LOCKS: Dict[str, threading.Lock] = {}
_START_LOCKS_GUARD = threading.Lock()


def channel_script(spec: ChannelSpec) -> Path:
    """返回渠道子进程入口脚本的绝对路径.

    provider 入口脚本统一放在 ``channels/providers/``，布局变化只影响这一个
    函数，调用方不必知道具体层级。
    """

    return (_PACKAGE_ROOT / "extensions" / "builtin" / "channels" / "providers" / spec.module).resolve()


def channel_module_name(spec: ChannelSpec) -> str:
    """返回以 ``-m`` 方式执行时对应的模块名."""

    return f"zero_agent.extensions.builtin.channels.providers.{Path(spec.module).stem}"


def channel_service_name(spec: ChannelSpec) -> str:
    """返回服务键，供进程表与前端状态共用."""

    return f"bots/{spec.module}"


def start_lock(spec: ChannelSpec) -> threading.Lock:
    """返回该渠道专用的启动锁，避免并发点击拉起两个进程."""

    with _START_LOCKS_GUARD:
        lock = _START_LOCKS.get(spec.id)
        if lock is None:
            lock = threading.Lock()
            _START_LOCKS[spec.id] = lock
        return lock


def _script_matches_cmdline(cmdline, script: Path, module_name: str) -> bool:
    """判断命令行是否执行的正是 ``script`` 或 ``module_name``."""

    arguments = [str(argument or "").strip().strip('"') for argument in (cmdline or [])]
    if len(arguments) < 2:
        return False
    skip_next = False
    for index, raw in enumerate(arguments[1:]):
        if skip_next:
            skip_next = False
            continue
        if raw == "-c":
            return False
        if raw == "-m":
            module_index = index + 2
            return module_index < len(arguments) and arguments[module_index] == module_name
        if raw in {"-W", "-X"}:
            skip_next = True
            continue
        if not raw or raw.startswith("-"):
            continue
        try:
            return Path(raw).expanduser().resolve(strict=False) == script
        except (OSError, RuntimeError, ValueError):
            return False
    return False


def _process_create_time(process):
    try:
        return process.create_time()
    except Exception:
        return None


def _process_identity_matches(process, create_time) -> bool:
    """PID 会被复用，动手前必须核对创建时间."""

    if create_time is None:
        return False
    try:
        return process.create_time() == create_time
    except Exception:
        return False


def _process_matches_script(process, script: Path, module_name: str) -> bool:
    try:
        return _script_matches_cmdline(process.cmdline(), script, module_name)
    except Exception:
        return False


def _iter_python_processes():
    """产出 ``(pid, process)``，跳过自身与非 Python 进程."""

    try:
        import psutil  # type: ignore
    except Exception:
        return
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.info["pid"] == os.getpid():
                continue
            name = (proc.info.get("name") or "").lower()
            if "python" not in name and "py.exe" not in name:
                continue
            yield int(proc.info["pid"]), proc
        except Exception:
            continue


def running_channels(specs) -> Dict[str, List[int]]:
    """返回正在运行的渠道进程，按服务键分组.

    Args:
        specs: 参与匹配的渠道声明序列.

    Returns:
        形如 ``{"bots/telegram_app.py": [1234]}`` 的映射；psutil 缺失时为空.
    """

    scripts = {
        channel_service_name(spec): (channel_script(spec), channel_module_name(spec))
        for spec in specs
    }
    out: Dict[str, List[int]] = {}
    for pid, proc in _iter_python_processes():
        try:
            cmdline = proc.cmdline()
        except Exception:
            continue
        for marker, (script, module_name) in scripts.items():
            if _script_matches_cmdline(cmdline, script, module_name):
                out.setdefault(marker, []).append(pid)
                break
    return out


def start_channel_process(spec: ChannelSpec) -> Tuple[bool, str]:
    """以分离子进程方式启动渠道入口脚本.

    Returns:
        ``(成功与否, 面向用户的说明)``。已运行时返回成功以及现有 PID。
    """

    service_name = channel_service_name(spec)
    running = running_channels((spec,))
    pids = running.get(service_name) or []
    if pids:
        return True, f"Already running {service_name} (pid={pids[0]})"

    script = channel_script(spec)
    if not script.is_file():
        return False, f"{service_name} 不存在"
    try:
        flags = 0
        if os.name == "nt":
            flags = 0x00000200 | 0x08000000
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            cwd=str(_PROJECT_ROOT),
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        # 起进程后稍等再投票：入口脚本的 import 错误会立刻退出。
        time.sleep(0.4)
        rc = proc.poll()
        if rc is not None:
            return False, f"启动失败 (退出码 {rc}): {service_name}"
        return True, f"Started {service_name} (pid={proc.pid})"
    except Exception as exc:
        return False, f"启动失败: {type(exc).__name__}: {exc}"


def stop_channel_process(spec: ChannelSpec) -> Tuple[bool, str]:
    """停止渠道进程及其子进程（先 terminate，再 kill 兜底）."""

    service_name = channel_service_name(spec)
    script = channel_script(spec)
    module_name = channel_module_name(spec)
    try:
        import psutil  # type: ignore
    except Exception:
        return False, "psutil 未安装，无法停止渠道"

    pids = running_channels((spec,)).get(service_name, [])
    if not pids:
        return True, f"{service_name} 已停止"

    parents = []
    for pid in pids:
        try:
            process = psutil.Process(pid)
            if not _process_matches_script(process, script, module_name):
                continue
            identity = _process_create_time(process)
            if identity is not None:
                parents.append((process, identity))
        except Exception:
            continue
    if not parents:
        return True, f"{service_name} 已停止"

    targets = []
    seen_pids = set()

    def add_target(process, identity, is_parent):
        pid = getattr(process, "pid", None)
        if pid in seen_pids or identity is None:
            return
        seen_pids.add(pid)
        targets.append((process, identity, is_parent))

    for parent, identity in parents:
        add_target(parent, identity, True)
        try:
            children = parent.children(recursive=True)
        except Exception:
            children = []
        for child in children:
            add_target(child, _process_create_time(child), False)

    processes = [record[0] for record in targets]
    for process, identity, is_parent in targets:
        try:
            if not _process_identity_matches(process, identity):
                continue
            if is_parent and not _process_matches_script(process, script, module_name):
                continue
            process.terminate()
        except Exception:
            pass
    _, alive = psutil.wait_procs(processes, timeout=3.0)
    alive_pids = {process.pid for process in alive}
    for process, identity, is_parent in targets:
        try:
            if process.pid not in alive_pids or not _process_identity_matches(process, identity):
                continue
            if is_parent and not _process_matches_script(process, script, module_name):
                continue
            process.kill()
        except Exception:
            pass
    pid_text = ",".join(str(process.pid) for process, _ in parents)
    return True, f"Stopped {service_name} (pids={pid_text})"
