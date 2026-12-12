"""记忆系统管理.

MemoryManager: 管理文件式分层记忆（L0-L4），提供系统提示词增强。
记忆分层:
    L0 (META-SOP): sops/memory_management_sop.md — 记忆更新的元规则.
    L1 (Insight): global_mem_insight.txt — 极简索引，L2/L3 变更时同步.
    L2 (Facts): global_mem.txt — 验证过的环境事实（路径/凭证/配置）.
    L3 (SOPs): sops/*.md — 标准操作流程.
    L4 (Archive): L4_raw_sessions/ — 历史会话存档.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Callable, Iterable, Optional

from zero_agent.core.exceptions import ConfigError
from zero_agent.memory import journal
from zero_agent.memory.preferences import (
    Preference,
    PreferenceConflict,
    PreferenceStore,
)
from zero_agent.utils.files import display_path, project_root


_ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets"
_SOP_SEED_DIR = _ASSETS_DIR / "memory_seed" / "sops"


# Hashes of previously shipped SOP seeds. A user file whose content still
# matches one of these was never edited, so a newer seed may replace it;
# anything else is a user edit and must be preserved. Keeping the old text
# would leave instructions pointing at removed tools (for example
# code_run(inline_eval=True)).
_LEGACY_SEED_SHA256: dict[str, frozenset[str]] = {
    "plan_sop.md": frozenset({
        "6296938674f7755ebbab18680769d8a3ca397138a828bb53289f037bc4b0437c",
        "2d5e3810511b02bf01413c308db756761928adb06b2dc37f45846b27b24c4894",  # 48f8fba
    }),
    "autonomous_operation_sop.md": frozenset({
        "7ea8a52d727028eccda0ca23a34d9e99ce55458c6c84faeb3340b5ca4d4a2d0b",
    }),
    "memory_management_sop.md": frozenset({
        "4013f3318adc695588389c4b18053932a237778015c4989e8d63fa8e648eebd7",
        "fb8a38b1cf5c10a10d937783139ef493a4f252092f08edc0564deac23fc668e0",  # 4af395b
    }),
}


def _file_sha256(path: Path) -> str:
    """Return the hex digest of a file, or "" when it cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _is_unmodified_legacy_seed(relative: str, current: Path) -> bool:
    """True when ``current`` still equals a previously shipped seed."""
    legacy = _LEGACY_SEED_SHA256.get(relative)
    if not legacy:
        return False
    return _file_sha256(current) in legacy


def _asset_text(name: str) -> str:
    try:
        return (_ASSETS_DIR / name).read_text(encoding="utf-8")
    except OSError:
        return ""


def _validate_profile_text(text: str) -> None:
    """Reject profile payloads that would corrupt the file or prompt."""
    if not isinstance(text, str):
        raise ValueError("profile must be a string")
    if "\x00" in text:
        raise ValueError("profile must not contain NUL")
    if len(text.encode("utf-8")) > 32768:
        raise ValueError("profile exceeds 32 KiB")


class ProfileConflict(ValueError):
    """The profile changed since the caller read its revision."""

    def __init__(self, expected_revision: str, actual_revision: str) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            "profile conflict: expected revision "
            f"{expected_revision}, current is {actual_revision}"
        )


class MemoryManager:
    """记忆系统管理器.

    管理文件式分层记忆目录，提供初始化、系统提示词增强等功能。
    管理画像、作用域偏好和 L1/L2 文件变更，SOP 仍由单独的发布流程管理。

    Attributes:
        memory_dir: 记忆文件存储目录的绝对路径.
        workspace_dir: 工作目录的绝对路径.
    """

    def __init__(
        self,
        memory_dir: str = "./memory",
        workspace_dir: str = "./workspace",
        language: str | None = None,
    ) -> None:
        """初始化 MemoryManager.

        Args:
            memory_dir: 记忆文件存储目录.
            workspace_dir: 工作目录.
            language: 记忆上下文语言 ("zh" 或 "en").
        """
        self.memory_dir = os.path.abspath(memory_dir)
        self.workspace_dir = os.path.abspath(workspace_dir)
        self.language = "en" if language == "en" else "zh"
        self._preferences = PreferenceStore(self.preferences_path)
        self._profile_write = threading.local()

    def init_memory(self) -> None:
        """初始化记忆目录和默认文件.

        创建 memory_dir 及 L1/L2 默认文件（仅当文件不存在时）。
        已有文件不会被覆盖。
        SOP 文件只从 memory_dir/sops 读取；不维护第二套 package fallback。
        """
        os.makedirs(self.memory_dir, exist_ok=True)

        # Seed only absent files. First observation of an existing user file
        # is a baseline, not an edit or permission to replace it.
        with self._preferences.file_transaction() as db:
            for name in journal.FILES:
                path = Path(self.memory_dir) / name
                try:
                    text = journal.read_file(path)
                except (ValueError, OSError):
                    continue
                if text is None:
                    if name == "global_mem.txt":
                        text = "# [Global Memory - L2]\n"
                    elif name == "global_mem_insight.txt":
                        text = _asset_text(f"global_mem_insight_template{self._lang_suffix()}.txt")
                    else:
                        text = _asset_text(name)
                    try:
                        journal.seed(db, path, text)
                    except FileExistsError:
                        pass  # An editor created it after the initial read.
                    try:
                        text = journal.read_file(path)
                    except (ValueError, OSError):
                        continue
                journal.observe(db, name, text)

        # L4: 历史会话存档目录
        l4_dir = os.path.join(self.memory_dir, "L4_raw_sessions")
        os.makedirs(l4_dir, exist_ok=True)
        self._seed_sops()

    @property
    def preferences_path(self) -> str:
        """作用域偏好规则数据库路径."""
        return os.path.join(self.memory_dir, "preferences.db")

    @property
    def profile_path(self) -> str:
        """用户画像文件路径."""
        return os.path.join(self.memory_dir, "user_profile.md")

    def read_user_profile(self) -> str:
        """读取用户画像；文件缺失时返回空字符串."""
        try:
            with open(self.profile_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def read_profile_snapshot(self) -> tuple[str, str]:
        """Return the exact UTF-8 profile text and the revision for those bytes."""
        with self._preferences.file_transaction() as db:
            text = journal.read_file(Path(self.profile_path))
            return text or "", journal.profile_revision(db, text)

    def profile_revision(self) -> str:
        """Return the revision used for compare-and-swap profile writes."""
        return self.read_profile_snapshot()[1]

    def save_user_profile(
        self, text: str, expected_revision: str | None = None,
        *, source: str = "desktop", task_id: str = "",
    ) -> str:
        """Write the profile, refusing to clobber a newer revision.

        Args:
            text: 完整画像文本.
            expected_revision: revision returned by :meth:`profile_revision`.
                ``None`` keeps the legacy unconditional-write behavior; the
                desktop and tool paths always pass a concrete revision.

        Returns:
            写入后的新 ``profile_revision``.

        Raises:
            ValueError: 画像内容不合法.
            ProfileConflict: 文件在读取后已被其他写入者修改.
        """
        _validate_profile_text(text)
        with self._preferences.file_transaction() as db:
            edit = journal.FileEdit(db, Path(self.profile_path), source, task_id)
            if expected_revision is not None:
                current = edit.profile_revision()
                if expected_revision != current:
                    raise ProfileConflict(expected_revision, current)
            self._apply(edit, text)
            return edit.profile_revision()

    def mutate_user_profile(
        self, mutator: Callable[[str], str], *, source: str = "user", task_id: str = "",
    ) -> str:
        """Atomically apply a text transform under the profile lock.

        Used by the agent tool for legacy add/remove so two concurrent edits
        cannot overwrite each other with a stale full-text copy.
        """
        with self._preferences.file_transaction() as db:
            edit = journal.FileEdit(db, Path(self.profile_path), source, task_id)
            updated = mutator(edit.text or "")
            self._apply(edit, updated)
            return updated

    def _apply(self, edit: journal.FileEdit, text: str) -> None:
        if not isinstance(text, str):
            raise ValueError("memory text must be a string")
        if edit.path.name != journal.PROFILE:
            edit.write(text)
            return
        # Keep the guarded public profile writer as the single write boundary
        # without taking a second SQLite writer lock in the nested call.
        self._profile_write.edit = edit
        try:
            self.write_user_profile(text)
        finally:
            del self._profile_write.edit

    def write_user_profile(self, text: str) -> None:
        """原子写入用户画像，并做基本安全检查.

        Args:
            text: 完整画像文本.

        Raises:
            ValueError: 非字符串、含 NUL 或超过 32 KiB.
        """
        _validate_profile_text(text)
        active = getattr(self._profile_write, "edit", None)
        if active is not None:
            active.write(text)
            return
        with self._preferences.file_transaction() as db:
            journal.FileEdit(db, Path(self.profile_path), "user", "").write(text)

    def edit_from_tool(
        self, name: str, transform: Callable[[str | None], str], *, tool: str, task_id: str,
    ) -> None:
        """Apply one agent file operation against the current locked snapshot."""
        if name not in journal.FILES:
            raise ValueError("not an editable memory file")
        with self._preferences.file_transaction() as db:
            edit = journal.FileEdit(db, Path(self.memory_dir) / name, f"agent:{tool}", task_id)
            updated = transform(edit.text)
            if updated == edit.text:
                return
            self._apply(edit, updated)

    def history(self, limit: int = 50, *, observe: bool = True) -> list[dict]:
        """Read recent changes, optionally recording external edits first."""
        if not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("history limit must be between 1 and 1000")
        if not observe:
            return self._preferences.read_history(limit)
        root = Path(self.memory_dir)
        if not Path(self.preferences_path).exists() and not any((root / name).exists() for name in journal.FILES):
            return []
        with self._preferences.file_transaction() as db:
            for name in journal.FILES:
                try:
                    text = journal.read_file(root / name)
                except (ValueError, OSError):
                    continue
                journal.observe(db, name, text)
            return journal.history(db, limit)

    def undo(self, change_id: str) -> None:
        """Undo one current change; never replay over intervening updates."""
        if not isinstance(change_id, str) or not Path(self.preferences_path).is_file():
            raise ValueError("unknown change; check memory history")
        with self._preferences.file_transaction() as db:
            row = journal.latest(db, change_id)
            name = row["target"]
            if name not in journal.FILES:
                self._preferences.undo(db, row)
                return
            edit = journal.FileEdit(db, Path(self.memory_dir) / name, "undo", row["task_id"])
            if edit.text != row["after"]:
                raise ValueError("memory conflict: file changed outside ZeroAgent; refresh history")
            if row["before"] is None:
                edit.write(None)  # Undo creation, not an empty file.
            else:
                self._apply(edit, row["before"])

    def organize(self, *, dry_run: bool = True) -> dict:
        """Preview or apply reversible, exact duplicate cleanup. Never visit SOPs."""
        changes = []
        skipped = []
        for name in journal.FILES:
            path = Path(self.memory_dir) / name
            try:
                text = journal.read_file(path)
            except (ValueError, OSError):
                skipped.append(name)
                continue
            if not text:
                continue
            if journal.sensitive(text):
                skipped.append(name)
                continue
            cleaned, removed = journal.organize_text(text)
            if not removed:
                continue
            if not dry_run:
                with self._preferences.file_transaction() as db:
                    edit = journal.FileEdit(db, path, "organize", "")
                    if edit.text != text:
                        raise ValueError("memory conflict: file changed; preview again")
                    self._apply(edit, cleaned)
            changes.append({"path": name, "removed": removed, "reason": "duplicate bullets"})
        return {"dry_run": dry_run, "changes": changes, "skipped": skipped}

    def get_global_memory_context(self, project_id: str = "", task_kind: str = "") -> str:
        """构建系统提示词中的记忆上下文部分.

        读取 L1 索引文件，与记忆结构说明模板组合，
        生成注入到系统提示词中的记忆上下文。作用域偏好先于画像自由文本
        注入，避免新纠正落在画像的 4000 字符截断点之后。

        Args:
            project_id: 当前任务的稳定项目标识.
            task_kind: 当前任务类型（例如 weekly_report）.

        Returns:
            记忆上下文字符串，可直接拼接到系统提示词末尾.
            若 L1 文件不存在则返回仅含结构说明的字符串.
        """
        prompt = "\n"
        project = project_root()
        prompt += f"cwd = {display_path(self.workspace_dir, project)} (./)\n"
        prompt += f"\n[Memory] ({display_path(self.memory_dir, project)})\n"
        prompt += _asset_text(f"insight_fixed_structure{self._lang_suffix()}.txt")
        l1_path = os.path.join(self.memory_dir, "global_mem_insight.txt")
        prompt += f"\n{display_path(l1_path, project)}:\n"

        # L1 索引内容
        l1_path = os.path.join(self.memory_dir, "global_mem_insight.txt")
        if os.path.exists(l1_path):
            try:
                with open(l1_path, "r", encoding="utf-8", errors="replace") as f:
                    prompt += f.read()
                prompt += "\n"
            except (OSError, UnicodeDecodeError):
                pass

        effective: list[Preference] = []
        try:
            effective = self.resolve_preferences(project_id, task_kind)
        except (OSError, ValueError, sqlite3.Error):
            # A sandboxed/read-only memory dir must not break prompt assembly;
            # the agent tool still reports the storage error when it writes.
            effective = []
        if effective:
            prompt += "\n[Scoped Preferences] (effective for this task)\n"
            for pref in effective:
                prompt += f"- {pref.key} = {pref.value}  [{pref.scope_token}]\n"

        profile = self.read_user_profile().strip()
        if profile:
            prompt += "\n[User Profile]\n"
            prompt += profile[:4000]
            if len(profile) > 4000:
                prompt += "\n…(truncated; read user_profile.md for full text)"
            prompt += "\n"

        return prompt

    # ——— scoped preferences ———
    def list_preferences(self) -> list[Preference]:
        """All stored scoped rules (not only the ones effective here)."""
        return self._preferences.list()

    def resolve_preferences(
        self, project_id: str = "", task_kind: str = "",
    ) -> list[Preference]:
        """Rules effective for ``project_id``/``task_kind``, most specific wins."""
        return self._preferences.resolve(project_id, task_kind)

    def set_preference(
        self,
        *,
        scope: str = "global",
        key: str,
        value: str,
        project_id: str = "",
        task_kind: str = "",
        expected_revision: int | None = None,
        source: str = "",
    ) -> Preference:
        """Create or replace one scoped rule.

        ``expected_revision=0`` creates only and conflicts if the rule exists;
        a positive value must match the current row; ``None`` lets the agent
        tool replace the current value (an explicit user correction).
        """
        return self._preferences.set(
            scope=scope,
            project_id=project_id,
            task_kind=task_kind,
            key=key,
            value=value,
            expected_revision=expected_revision,
            source=source,
        )

    def withdraw_preference(
        self,
        *,
        scope: str = "global",
        key: str,
        project_id: str = "",
        task_kind: str = "",
        expected_revision: int | None = None,
        source: str = "desktop",
    ) -> Preference:
        """Remove one scoped rule by identity, never by remembered wording."""
        return self._preferences.withdraw(
            scope=scope,
            project_id=project_id,
            task_kind=task_kind,
            key=key,
            expected_revision=expected_revision,
            source=source,
        )

    def withdraw_scope_preferences(
        self,
        *,
        scope: str,
        project_id: str = "",
        task_kind: str = "",
        keep: Iterable[str] = (),
        source: str = "desktop",
    ) -> list[Preference]:
        """Retract one project/task exception while preserving named rules."""
        return self._preferences.withdraw_scope(
            scope=scope,
            project_id=project_id,
            task_kind=task_kind,
            keep=keep,
            source=source,
        )

    def _lang_suffix(self) -> str:
        return "_en" if self.language == "en" else ""

    def _seed_sops(self) -> None:
        """Copy bundled SOP seeds into memory_dir/sops without overwriting."""
        if not _SOP_SEED_DIR.is_dir():
            raise ConfigError(f"Memory SOP seed assets are required: {_SOP_SEED_DIR}")

        target_root = Path(self.memory_dir) / "sops"
        target_root.mkdir(parents=True, exist_ok=True)
        for src in _SOP_SEED_DIR.rglob("*"):
            rel = src.relative_to(_SOP_SEED_DIR)
            dst = target_root / rel
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                shutil.copy2(src, dst)
                continue
            if _is_unmodified_legacy_seed(rel.as_posix(), dst):
                shutil.copy2(src, dst)

    def get_sop_path(self, sop_name: str) -> Optional[str]:
        """查找 SOP 文件的完整路径.

        只在 memory_dir/sops 下查找，支持 .md 扩展名。

        Args:
            sop_name: SOP 名称（不含扩展名或含扩展名）.

        Returns:
            文件路径，未找到时返回 None.
        """
        sops_dir = os.path.join(self.memory_dir, "sops")
        direct = os.path.join(sops_dir, sop_name)
        if os.path.isfile(direct):
            return direct
        candidate = os.path.join(sops_dir, f"{sop_name}.md")
        if os.path.isfile(candidate):
            return candidate
        return None

    def list_sops(self) -> list[str]:
        """列出 memory_dir/sops 下所有 SOP 文件（.md）.

        Returns:
            SOP 文件名列表（不含路径）.
        """
        sops: list[str] = []
        sops_dir = os.path.join(self.memory_dir, "sops")
        if not os.path.isdir(sops_dir):
            return sops
        for entry in os.listdir(sops_dir):
            if entry.endswith(".md") or os.path.isdir(os.path.join(sops_dir, entry)):
                sops.append(entry)
        return sorted(sops)
