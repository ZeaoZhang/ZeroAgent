"""会话响应日志的目录状态（前端 / runner / 渠道共享）.

这个模块只持有「当前进程把 model_responses_*.txt 写到哪里」这一件事，
放在 ``zero_agent.utils`` 是为了让 runner 与 CLI 不必 import IM 渠道扩展。
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["default_sessions_dir", "sessions_dir", "sessions_glob", "set_sessions_dir"]

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
_sessions_dir = os.path.join(_PROJECT_ROOT, "workspace", "sessions")


def default_sessions_dir() -> str:
    """返回未覆盖时的默认会话日志目录."""

    return os.path.join(_PROJECT_ROOT, "workspace", "sessions")


def sessions_dir() -> str:
    """返回当前生效的会话日志目录."""

    return _sessions_dir


def sessions_glob() -> str:
    """返回当前会话日志的 glob 模式."""

    return os.path.join(_sessions_dir, "model_responses_*.txt")


def set_sessions_dir(path: str) -> None:
    """在运行时覆盖会话日志目录.

    Args:
        path: 新的目录；调用方负责传入绝对路径（CLI/桌面端都这么做）.
    """

    global _sessions_dir
    _sessions_dir = path
