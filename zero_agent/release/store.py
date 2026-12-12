"""候选发布存储：把助手推断的自修改暂存到独立目录，绝不直接生效.

设计边界（与 ``docs/extension-design.md`` 第十五节一致）：

- 候选目录位于插件/技能扫描路径之外，任务结束时的 ``sync_plugins``
  和下次启动都不会导入它。
- 每个候选记录改动目标的绝对路径、相对路径、暂存内容哈希与提交时的
  live 基础哈希。发布时重新比对基础哈希，避免覆盖用户/开发者的并发修改。
- 暂存内容按内容寻址保存，记录本身不可执行；只有 :mod:`zero_agent.release.apply`
  在校验通过后才把它原子地写到 live 路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA_VERSION = 1
VALID_KINDS = ("core", "sop", "plugin")
VALID_STATUSES = (
    "staged",
    "verified",
    "verification_failed",
    "released",
    "rolled_back",
)

_FORBIDDEN_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_CANDIDATE_DIRNAME = "candidate_releases"


class CandidateError(RuntimeError):
    """候选发布流程中的可恢复错误（CLI 以非零码退出）."""


def content_sha256(data: bytes) -> str:
    """Return the sha256 of raw content."""

    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Optional[Path]) -> str:
    """Return a file's content hash, or ``""`` when it does not exist.

    Content (not mtime/size) is hashed: a release must be bound to the exact
    bytes that were replayed and tested, even if a tool touches the file later.
    """

    if path is None:
        return ""
    try:
        return content_sha256(Path(path).read_bytes())
    except (OSError, ValueError):
        return ""


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write *data* via a temp file + fsync + os.replace."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    _atomic_write(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode=mode,
    )


def _safe_relative(path: str) -> Path:
    """Validate a manifest relative path: no absolute, no ``..`` traversal."""

    candidate = Path(path)
    if candidate.is_absolute() or not candidate.parts:
        raise CandidateError(f"unsafe relative path: {path!r}")
    if any(part in {"..", ""} for part in candidate.parts):
        raise CandidateError(f"unsafe relative path: {path!r}")
    return candidate


def _under(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path.resolve()), str(root.resolve())]) == str(root.resolve())
    except ValueError:
        return False


def _ignore_bytecode(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in {"__pycache__", ".pytest_cache"} or name.endswith((".pyc", ".pyo"))}


@dataclass
class CandidateRecord:
    """A staged change set plus its verification/release metadata."""

    id: str
    kind: str
    name: str
    status: str
    created_at: str
    candidate_sha256: str
    targets: list[dict[str, Any]] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    notes: str = ""
    project_root: str = ""
    extensions_home: str = ""
    memory_dir: str = ""
    config_path: str = ""
    verification: dict[str, Any] = field(default_factory=dict)
    release: dict[str, Any] = field(default_factory=dict)
    rollback: dict[str, Any] = field(default_factory=dict)
    schema: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "candidate_sha256": self.candidate_sha256,
            "targets": self.targets,
            "tests": self.tests,
            "notes": self.notes,
            "project_root": self.project_root,
            "extensions_home": self.extensions_home,
            "memory_dir": self.memory_dir,
            "config_path": self.config_path,
            "verification": self.verification,
            "release": self.release,
            "rollback": self.rollback,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CandidateRecord":
        if not isinstance(data, dict):
            raise CandidateError("candidate manifest must be an object")
        if data.get("schema") != SCHEMA_VERSION:
            raise CandidateError(f"unsupported candidate schema: {data.get('schema')!r}")
        for key in ("id", "kind", "name", "status", "created_at", "candidate_sha256"):
            if not isinstance(data.get(key), str) or not data.get(key):
                raise CandidateError(f"candidate manifest missing {key}")
        if data["kind"] not in VALID_KINDS:
            raise CandidateError(f"unknown candidate kind: {data['kind']!r}")
        if data["status"] not in VALID_STATUSES:
            raise CandidateError(f"unknown candidate status: {data['status']!r}")
        targets = data.get("targets")
        if not isinstance(targets, list) or not targets:
            raise CandidateError("candidate manifest has no targets")
        return cls(
            id=data["id"],
            kind=data["kind"],
            name=data["name"],
            status=data["status"],
            created_at=data["created_at"],
            candidate_sha256=data["candidate_sha256"],
            targets=targets,
            tests=list(data.get("tests") or []),
            notes=str(data.get("notes") or ""),
            project_root=str(data.get("project_root") or ""),
            extensions_home=str(data.get("extensions_home") or ""),
            memory_dir=str(data.get("memory_dir") or ""),
            config_path=str(data.get("config_path") or ""),
            verification=dict(data.get("verification") or {}),
            release=dict(data.get("release") or {}),
            rollback=dict(data.get("rollback") or {}),
        )

    @property
    def directory(self) -> Path:
        return Path(self._directory)  # type: ignore[attr-defined]

    def target_paths(self) -> list[Path]:
        return [Path(target["path"]) for target in self.targets]


def _compute_candidate_hash(kind: str, name: str, targets: list[dict[str, Any]]) -> str:
    rows = [f"kind:{kind}", f"name:{name}"]
    for target in sorted(targets, key=lambda item: str(item.get("path", ""))):
        rows.append(
            "|".join((
                str(target.get("path", "")),
                str(target.get("content_sha256", "")),
                str(target.get("missing", False)),
            ))
        )
    return content_sha256("\n".join(rows).encode("utf-8"))


class CandidateStore:
    """File-backed candidate store rooted outside plugin/skill discovery."""

    def __init__(
        self,
        *,
        root: Optional[Path | str] = None,
        home: Optional[Path | str] = None,
        project_root_path: Optional[Path | str] = None,
        extensions_home: Optional[Path | str] = None,
        memory_dir: Optional[Path | str] = None,
        config_path: Optional[Path | str] = None,
        replay_config: Optional[Path | str] = None,
    ) -> None:
        env_home = os.environ.get("ZA_RELEASE_HOME", "").strip()
        resolved_home = Path(home or env_home or os.path.expanduser("~/.zeroagent")).expanduser()
        env_root = os.environ.get("ZA_RELEASE_ROOT", "").strip()
        self.root = Path(root or env_root or (resolved_home / _CANDIDATE_DIRNAME)).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        if project_root_path is None:
            from zero_agent.utils.files import project_root

            project_root_path = project_root()
        self.project_root = Path(project_root_path).expanduser().resolve()
        self.extensions_home = Path(
            extensions_home or resolved_home
        ).expanduser().resolve()
        self.memory_dir = Path(memory_dir or (self.project_root / "memory")).expanduser().resolve()
        env_config = os.environ.get("ZA_CONFIG_PATH", "").strip()
        self.config_path = Path(
            config_path or env_config or (self.project_root / "config.yaml")
        ).expanduser().resolve()
        env_replay = os.environ.get("ZA_RELEASE_REPLAY_CONFIG", "").strip()
        replay_value = replay_config or env_replay
        self.replay_config: Optional[Path] = (
            Path(replay_value).expanduser().resolve() if replay_value else None
        )

    @classmethod
    def from_config(
        cls,
        config_path: Optional[Path | str] = None,
        *,
        home: Optional[Path | str] = None,
        root: Optional[Path | str] = None,
        memory_dir: Optional[Path | str] = None,
        replay_config: Optional[Path | str] = None,
    ) -> "CandidateStore":
        """Build a store from ``config.yaml`` without importing a full agent."""

        env_config = os.environ.get("ZA_CONFIG_PATH", "").strip()
        path = Path(config_path or env_config or (Path.cwd() / "config.yaml")).expanduser().resolve()
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                import yaml

                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                data = loaded if isinstance(loaded, dict) else {}
            except Exception:  # noqa: BLE001 - CLI 会给出后续缺省值
                data = {}
        base = path.parent
        extensions = data.get("extensions") or {}
        extensions_home = home or extensions.get("home") or os.path.expanduser("~/.zeroagent")
        extensions_home_path = Path(str(extensions_home)).expanduser()
        if not extensions_home_path.is_absolute():
            extensions_home_path = base / extensions_home_path
        memory_path = Path(memory_dir or data.get("memory_dir") or "./memory").expanduser()
        if not memory_path.is_absolute():
            memory_path = base / memory_path
        return cls(
            root=root,
            home=extensions_home_path,
            project_root_path=base,
            extensions_home=extensions_home_path,
            memory_dir=memory_path,
            config_path=path,
            replay_config=replay_config,
        )

    # ---- discovery ------------------------------------------------------

    def _manifest_path(self, record_id: str) -> Path:
        return self.root / record_id / "manifest.json"

    def records(self) -> list[CandidateRecord]:
        """Return all valid manifests, newest first; broken records are skipped."""

        records: list[CandidateRecord] = []
        if not self.root.is_dir():
            return records
        for entry in sorted(self.root.iterdir(), key=lambda item: item.name, reverse=True):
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
            records.append(record)
        return records

    def get(self, record_id: str) -> CandidateRecord:
        """Load one record by full id or unique prefix."""

        record_id = str(record_id or "").strip()
        if not record_id:
            raise CandidateError("candidate id is required")
        if "/" in record_id or "\\" in record_id or record_id.startswith("."):
            raise CandidateError("invalid candidate id")
        direct = self._manifest_path(record_id)
        if direct.is_file():
            record = CandidateRecord.from_dict(json.loads(direct.read_text(encoding="utf-8")))
            record._directory = str(direct.parent)  # type: ignore[attr-defined]
            return record
        matches = [record for record in self.records() if record.id.startswith(record_id)]
        if not matches:
            raise CandidateError(f"candidate not found: {record_id}")
        if len(matches) > 1:
            raise CandidateError(f"ambiguous candidate id prefix: {record_id}")
        return matches[0]

    def save(self, record: CandidateRecord) -> None:
        """Persist a record atomically."""

        directory = Path(getattr(record, "_directory", self.root / record.id))
        record._directory = str(directory)  # type: ignore[attr-defined]
        _write_json(directory / "manifest.json", record.to_dict())

    def stage_file(self, record: CandidateRecord, target: Path, data: bytes, *, mode: int) -> dict[str, Any]:
        """Store one staged file under the record and return its manifest entry."""

        directory = Path(getattr(record, "_directory", self.root / record.id))
        kind_root = self.root_for_kind(record.kind)
        stage_relative = _safe_relative(str(target.relative_to(kind_root)))
        try:
            display_relative = str(target.relative_to(self.project_root))
        except ValueError:
            # Plugin/SOP homes may live outside the project; keep a stable
            # store-relative display path instead of an absolute one.
            display_relative = f"{record.kind}/{stage_relative}"
        stage_path = directory / "stage" / stage_relative
        _atomic_write(stage_path, data, mode=0o600)
        entry = {
            "path": str(target),
            "relative": display_relative,
            "stage": str(stage_relative),
            "content_sha256": content_sha256(data),
            "base_sha256": file_sha256(target),
            "missing": not target.exists(),
            "mode": mode,
        }
        record.targets.append(entry)
        return entry

    def stage_path_for(self, record: CandidateRecord, target_relative: str) -> Path:
        directory = Path(getattr(record, "_directory", self.root / record.id))
        return directory / "stage" / _safe_relative(target_relative)

    # ---- path policy ----------------------------------------------------

    def root_for_kind(self, kind: str) -> Path:
        if kind == "core":
            return self.project_root / "zero_agent"
        if kind == "plugin":
            return self.extensions_home / "extensions"
        if kind == "sop":
            return self.memory_dir / "sops"
        raise CandidateError(f"unknown candidate kind: {kind!r}")

    def validate_target(self, kind: str, target: Path) -> Path:
        """Resolve and validate a live target path for the given kind."""

        target = target.expanduser()
        if not target.is_absolute():
            target = self.project_root / target
        target = target.resolve()
        if kind == "core":
            if target.suffix != ".py":
                raise CandidateError("core candidates must target a .py file")
            if not _under(target, self.project_root / "zero_agent"):
                raise CandidateError("core candidate must stay inside zero_agent/")
        elif kind == "plugin":
            root = self.extensions_home / "extensions"
            if not _under(target, root):
                raise CandidateError("plugin candidate must stay inside extensions/")
            relative = target.relative_to(root)
            if len(relative.parts) == 1 and target.suffix != ".py":
                raise CandidateError("single-file plugin must be a .py file")
            if len(relative.parts) > 1 and relative.parts[0].startswith((".", "_")):
                raise CandidateError("plugin name cannot start with '.' or '_'")
        elif kind == "sop":
            root = self.memory_dir / "sops"
            if not _under(target, root):
                raise CandidateError("SOP candidate must stay inside memory/sops/")
            if target.suffix != ".md":
                raise CandidateError("SOP candidate must be a .md file")
        else:
            raise CandidateError(f"unknown candidate kind: {kind!r}")
        return target


def _sanitize_name(name: str) -> str:
    cleaned = _FORBIDDEN_NAME.sub("_", str(name or "").strip())
    return cleaned.strip("._") or "candidate"


def _iter_source_files(source: Path) -> list[tuple[Path, int]]:
    """Return ``(path, mode)`` for a file or every regular file in a directory."""

    if source.is_symlink():
        raise CandidateError("candidate source must not be a symlink")
    if source.is_file():
        return [(source, stat.S_IMODE(source.stat().st_mode))]
    if source.is_dir():
        files: list[tuple[Path, int]] = []
        for item in sorted(source.rglob("*")):
            if item.is_symlink():
                raise CandidateError(f"candidate source contains a symlink: {item}")
            if not item.is_file():
                continue
            if "__pycache__" in item.parts or item.suffix in {".pyc", ".pyo"}:
                continue
            files.append((item, stat.S_IMODE(item.stat().st_mode)))
        if not files:
            raise CandidateError(f"candidate source directory is empty: {source}")
        return files
    raise CandidateError(f"candidate source does not exist: {source}")


def propose_candidate(
    store: CandidateStore,
    *,
    kind: str,
    name: str,
    source: Path | str,
    target: Optional[Path | str] = None,
    tests: Iterable[str] = (),
    notes: str = "",
    base_file: Optional[Path | str] = None,
) -> CandidateRecord:
    """Stage an assistant-proposed update without touching the live tree.

    Args:
        store: Candidate store (resolved from config/home).
        kind: ``core`` / ``sop`` / ``plugin``.
        name: Human-readable candidate name (also the default plugin/SOP name).
        source: File or directory containing the proposed content.
        target: Optional explicit live target. Defaults: core has no default;
            plugin → ``extensions/<name>.py`` (or a directory for a dir source);
            SOP → ``memory/sops/<name>.md``.
        tests: Relevant test paths for core verification (project-relative).
        notes: Why the change was proposed (failure/replay reference).
        base_file: Optional file whose content records the pre-change base.
            Use this when the source is an already-edited live file so a
            concurrent user edit can still be detected.

    Returns:
        The staged :class:`CandidateRecord`.
    """

    if kind not in VALID_KINDS:
        raise CandidateError(f"unknown candidate kind: {kind!r}")
    source_path = Path(source).expanduser().resolve()
    safe_name = _sanitize_name(name)
    if not source_path.exists():
        raise CandidateError(f"candidate source does not exist: {source_path}")

    default_root = store.root_for_kind(kind)
    if target is None:
        if kind == "core":
            raise CandidateError("core candidates require --target (e.g. zero_agent/core/x.py)")
        if kind == "plugin":
            target_path = default_root / (
                safe_name if source_path.is_dir() else f"{safe_name}.py"
            )
        elif kind == "sop":
            target_path = default_root / f"{safe_name}.md"
        else:  # pragma: no cover - guarded by VALID_KINDS
            raise CandidateError(kind)
    else:
        target_path = Path(str(target)).expanduser()

    if kind == "plugin" and source_path.is_dir():
        target_path = store.validate_target(kind, target_path)
        if target_path.suffix == ".py":
            raise CandidateError("directory plugin candidate must target a directory")
    else:
        target_path = store.validate_target(kind, target_path)

    if kind == "core" and source_path.is_dir():
        raise CandidateError("core candidates stage one .py file at a time")

    source_files = _iter_source_files(source_path)
    if target_path.suffix == ".py" and len(source_files) != 1:
        raise CandidateError("single-file target requires exactly one source file")

    record_id = f"rel-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    directory = store.root / record_id
    (directory / "stage").mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    record = CandidateRecord(
        id=record_id,
        kind=kind,
        name=safe_name,
        status="staged",
        created_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        candidate_sha256="",
        tests=[str(item).strip() for item in tests if str(item).strip()],
        notes=str(notes or ""),
        project_root=str(store.project_root),
        extensions_home=str(store.extensions_home),
        memory_dir=str(store.memory_dir),
        config_path=str(store.config_path),
    )
    record._directory = str(directory)  # type: ignore[attr-defined]
    targets: list[dict[str, Any]] = []

    if source_path.is_dir():
        for file_path, mode in source_files:
            relative_suffix = file_path.relative_to(source_path)
            target_file = target_path / relative_suffix
            target_file = store.validate_target(kind, target_file)
            data = file_path.read_bytes()
            if base_file is not None:
                raise CandidateError("--base-file is only valid for a single-file candidate")
            entry = store.stage_file(record, target_file, data, mode=mode)
            targets.append(entry)
    else:
        file_path, mode = source_files[0]
        data = file_path.read_bytes()
        entry = store.stage_file(record, target_path, data, mode=mode)
        if base_file is not None:
            base_path = Path(base_file).expanduser()
            if not base_path.is_file():
                raise CandidateError(f"base file does not exist: {base_path}")
            entry["base_sha256"] = file_sha256(base_path)
            entry["missing"] = False
        targets.append(entry)

    record.targets = targets
    record.candidate_sha256 = _compute_candidate_hash(kind, safe_name, targets)
    store.save(record)
    return record


def refresh_candidate_hash(record: CandidateRecord) -> str:
    """Return the hash currently implied by the staged bytes.

    Also verifies that every staged file exists and matches the manifest, so a
    caller cannot release tampered stage content.
    """

    for target in record.targets:
        stage = record.directory / "stage" / _safe_relative(str(target.get("stage", "")))
        if not stage.is_file():
            raise CandidateError(f"staged file missing for {target.get('path')}")
        actual = file_sha256(stage)
        if actual != target.get("content_sha256"):
            raise CandidateError(
                f"staged content changed after verification: {target.get('path')}"
            )
    return _compute_candidate_hash(record.kind, record.name, record.targets)


def base_fingerprint(record: CandidateRecord) -> str:
    """Hash the recorded pre-change base state (targets + base hashes)."""

    rows = [
        f"{target.get('path')}|{target.get('base_sha256')}|{target.get('missing')}"
        for target in sorted(record.targets, key=lambda item: str(item.get("path", "")))
    ]
    return content_sha256("\n".join(rows).encode("utf-8"))


def discard_candidate(store: CandidateStore, record_id: str) -> None:
    """Remove a candidate directory (never touches live files)."""

    record = store.get(record_id)
    if record.status == "released":
        raise CandidateError("released candidates must be rolled back, not discarded")
    shutil.rmtree(record.directory, ignore_errors=True)
