"""工具边界来源标记：区分「助手通过文件工具写入」与同 UID 手工编辑.

候选目录与暂存哈希能挡住 staged 内容被直接复制到 live；但助手也可能用
``file_write`` / ``file_patch`` 直接把候选实现写进 live。文件工具在成功写入
self-modification 目标后登记 ``(path, content_sha256)``；核心热重启/插件重载
只拦截「live 内容哈希与最近一次工具写入一致且没有已发布候选」的情况。

这个标记**不是**对所有同 UID 手工编辑的隔离：编辑器/终端里的开发者改动没有
登记，仍按正常热更新生效。它只缩小「助手工具写入绕过候选发布」的缺口。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from zero_agent.release.store import file_sha256

_LEDGER = "assistant_writes.jsonl"


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _under(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path.resolve()), str(root.resolve())]) == str(root.resolve())
    except ValueError:
        return False


def _primary_root(home: Optional[Path | str]) -> Path:
    env_root = os.environ.get("ZA_RELEASE_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    if home:
        return (_resolved(home) / "candidate_releases")
    env_home = os.environ.get("ZA_RELEASE_HOME", "").strip()
    base = Path(env_home).expanduser() if env_home else Path(os.path.expanduser("~/.zeroagent"))
    return (base / "candidate_releases").resolve()


def _roots(home: Optional[Path | str], project_root_path: Optional[Path | str]) -> list[Path]:
    try:
        from zero_agent.release.guard import candidate_roots

        return candidate_roots(candidate_home=home, project_root_path=project_root_path)
    except Exception:  # noqa: BLE001 - 守卫自身失败不应阻断工具写入
        return [_primary_root(home)]


def _is_self_mod_target(
    path: Path,
    *,
    home: Optional[Path | str],
    project_root_path: Optional[Path | str],
    memory_dir: Optional[Path | str],
) -> bool:
    project = _resolved(project_root_path) if project_root_path else None
    if project and _under(path, project / "zero_agent"):
        return True
    home_path = _resolved(home) if home else None
    if home_path and _under(path, home_path / "extensions"):
        return True
    if memory_dir and _under(path, _resolved(memory_dir) / "sops"):
        return True
    return False


def record_assistant_write(
    path: str | Path,
    *,
    home: Optional[Path | str] = None,
    project_root_path: Optional[Path | str] = None,
    memory_dir: Optional[Path | str] = None,
    tool: str = "",
) -> None:
    """Record a successful assistant file-tool write to a self-mod target."""

    target = _resolved(path)
    if not target.is_file():
        return
    home_value = home or os.environ.get("ZA_RELEASE_HOME") or os.path.expanduser("~/.zeroagent")
    if not _is_self_mod_target(
        target,
        home=home_value,
        project_root_path=project_root_path,
        memory_dir=memory_dir,
    ):
        return
    root = _primary_root(home_value)
    try:
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        entry = {
            "path": str(target),
            "sha256": file_sha256(target),
            "tool": str(tool or ""),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        ledger = root / _LEDGER
        fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        return


def _entries(roots: Iterable[Path]) -> Iterable[dict[str, Any]]:
    for root in roots:
        ledger = root / _LEDGER
        if not ledger.is_file():
            continue
        try:
            lines = ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("path") and entry.get("sha256"):
                yield entry


def _released(path: Path, sha: str, roots: Iterable[Path]) -> bool:
    try:
        from zero_agent.release.guard import _records
    except Exception:  # noqa: BLE001
        return False
    for root in roots:
        for record in _records(root):
            if record.status != "released":
                continue
            for target in record.targets:
                if _resolved(str(target.get("path", ""))) == path:
                    if target.get("content_sha256") == sha:
                        return True
    return False


def assistant_write_violation(
    *,
    scope_root: Optional[Path | str] = None,
    target_path: Optional[Path | str] = None,
    home: Optional[Path | str] = None,
    project_root_path: Optional[Path | str] = None,
) -> str:
    """Return an error when live bytes match an unreleased assistant tool write.

    ``target_path`` is used for a plugin/SOP file; ``__init__.py`` scopes its
    package directory. ``scope_root`` is used for a whole core package tree.
    """

    roots = _roots(home, project_root_path)
    exact: Optional[Path] = None
    scope: Optional[Path] = None
    if target_path is not None:
        exact = _resolved(target_path)
        if exact.name == "__init__.py":
            scope = exact.parent
    elif scope_root is not None:
        scope = _resolved(scope_root)
    else:
        return ""

    for entry in _entries(roots):
        path = _resolved(entry["path"])
        matches = (exact is not None and path == exact) or (
            scope is not None and _under(path, scope)
        )
        if not matches or not path.is_file():
            continue
        if file_sha256(path) != entry["sha256"]:
            continue
        if _released(path, entry["sha256"], roots):
            continue
        return (
            f"unverified assistant file-tool write is live at {path}; "
            "stage it with `python -m zero_agent.release propose` and release it"
        )
    return ""
