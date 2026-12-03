"""生效边界守卫：未验证的候选内容不能通过普通重载/启动偷偷生效.

候选目录本身在插件/技能扫描路径之外，因此正常的 ``sync_plugins`` 与进程
启动不会导入暂存内容。这里额外挡住两种绕过：

1. 助手把候选内容直接复制到 live 核心文件，然后依赖核心热重启生效。
2. 助手把候选插件内容直接复制到 ``extensions/``，然后依赖下一轮插件重载生效。

只有状态为 ``released`` 的候选允许对应内容出现在 live 路径。用户/开发者
自己的改动不会被误伤：守卫只认「live 内容哈希 == 某个未发布候选的目标哈希」。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Optional

from zero_agent.release.store import CandidateError, CandidateRecord, file_sha256

_CANDIDATE_DIRNAME = "candidate_releases"
_DEFAULT_HOME = "~/.zeroagent"


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _under(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path.resolve()), str(root.resolve())]) == str(root.resolve())
    except ValueError:
        return False


def _config_extension_homes(project_root_path: Optional[Path]) -> list[Path]:
    homes: list[Path] = []
    candidates: list[Path] = []
    env_config = os.environ.get("ZA_CONFIG_PATH", "").strip()
    if env_config:
        candidates.append(Path(env_config).expanduser())
    if project_root_path is not None:
        candidates.append(Path(project_root_path) / "config.yaml")
    for config in candidates:
        if not config.is_file():
            continue
        try:
            import yaml

            data = yaml.safe_load(config.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 配置坏掉时不要阻断守卫
            continue
        if not isinstance(data, dict):
            continue
        home = (data.get("extensions") or {}).get("home")
        if not home:
            continue
        path = Path(str(home)).expanduser()
        if not path.is_absolute():
            path = config.parent / path
        homes.append(path)
    return homes


def candidate_roots(
    *,
    candidate_home: Optional[Path | str] = None,
    project_root_path: Optional[Path | str] = None,
) -> list[Path]:
    """Return candidate-store roots likely to affect this project."""

    roots: list[Path] = []
    env_root = os.environ.get("ZA_RELEASE_ROOT", "").strip()
    if env_root:
        roots.append(_resolved(env_root))
    env_home = os.environ.get("ZA_RELEASE_HOME", "").strip()
    if env_home:
        roots.append(_resolved(env_home) / _CANDIDATE_DIRNAME)
    if candidate_home:
        roots.append(_resolved(candidate_home) / _CANDIDATE_DIRNAME)
    project = Path(project_root_path).expanduser().resolve() if project_root_path else None
    for home in _config_extension_homes(project):
        roots.append(_resolved(home) / _CANDIDATE_DIRNAME)
    for home in (_DEFAULT_HOME, "~/.zeroagent"):
        roots.append(_resolved(home) / _CANDIDATE_DIRNAME)
    if project is not None:
        roots.append(project / ".candidate_releases")
    deduped: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(root)
    return deduped


def _records(root: Path) -> Iterable[CandidateRecord]:
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest = entry / "manifest.json"
        if not manifest.is_file():
            continue
        try:
            record = CandidateRecord.from_dict(json.loads(manifest.read_text(encoding="utf-8")))
        except (OSError, ValueError, CandidateError):
            continue
        record._directory = str(entry)  # type: ignore[attr-defined]
        yield record


def _roots_for(
    *,
    candidate_home: Optional[Path | str],
    project_root_path: Optional[Path | str],
) -> list[Path]:
    return candidate_roots(candidate_home=candidate_home, project_root_path=project_root_path)


def unverified_core_change(
    core_root: Path | str,
    *,
    candidate_home: Optional[Path | str] = None,
    project_root_path: Optional[Path | str] = None,
) -> str:
    """Return an error when live core contains unverified candidate bytes."""

    root = _resolved(core_root)
    for store_root in _roots_for(
        candidate_home=candidate_home,
        project_root_path=project_root_path,
    ):
        for record in _records(store_root):
            if record.kind != "core" or record.status == "released":
                continue
            for target in record.targets:
                path = Path(str(target.get("path", "")))
                if not _under(path, root) or not path.is_file():
                    continue
                if file_sha256(path) == target.get("content_sha256"):
                    return (
                        f"unverified candidate {record.id} ({record.name}) is live at "
                        f"{path}; run `python -m zero_agent.release release {record.id}` "
                        "or revert the file"
                    )
    from zero_agent.release.provenance import assistant_write_violation

    return assistant_write_violation(
        scope_root=root,
        home=candidate_home,
        project_root_path=project_root_path,
    )


def unverified_plugin_error(
    plugin_path: Path | str,
    *,
    home: Optional[Path | str] = None,
) -> str:
    """Return an error when a discovered plugin matches an unreleased candidate."""

    path = _resolved(plugin_path)
    scope = path.parent if path.name == "__init__.py" else path
    roots = _roots_for(candidate_home=home, project_root_path=None)
    for store_root in roots:
        for record in _records(store_root):
            if record.kind != "plugin" or record.status == "released":
                continue
            for target in record.targets:
                target_path = _resolved(str(target.get("path", "")))
                if not (
                    target_path == scope
                    or (scope.is_dir() and _under(target_path, scope))
                ):
                    continue
                if path.is_file() and file_sha256(path) == target.get("content_sha256"):
                    return (
                        f"unverified candidate {record.id} ({record.name}) is live at "
                        f"{path}; release or revert it before reloading"
                    )
                # Directory plugin: the entry file may not be the changed file.
                if target_path.is_file() and target_path.name != path.name:
                    if file_sha256(target_path) == target.get("content_sha256"):
                        return (
                            f"unverified candidate {record.id} ({record.name}) is live at "
                            f"{target_path}; release or revert it before reloading"
                        )
    from zero_agent.release.provenance import assistant_write_violation

    return assistant_write_violation(target_path=path, home=home)


def unverified_sop_error(
    sop_path: Path | str,
    *,
    home: Optional[Path | str] = None,
    project_root_path: Optional[Path | str] = None,
) -> str:
    """Return an error when a SOP file matches an unreleased candidate."""

    path = _resolved(sop_path)
    for store_root in _roots_for(
        candidate_home=home,
        project_root_path=project_root_path,
    ):
        for record in _records(store_root):
            if record.kind != "sop" or record.status == "released":
                continue
            for target in record.targets:
                target_path = _resolved(str(target.get("path", "")))
                if target_path == path and path.is_file():
                    if file_sha256(path) == target.get("content_sha256"):
                        return (
                            f"unverified candidate {record.id} ({record.name}) is live at "
                            f"{path}; release or revert it before it is used"
                        )
    from zero_agent.release.provenance import assistant_write_violation

    return assistant_write_violation(
        target_path=path,
        home=home,
        project_root_path=project_root_path,
    )
