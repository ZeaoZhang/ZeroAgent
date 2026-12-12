"""Memory changes are visible, reversible and scoped to one local memory root."""

import errno
import json
import os
import sqlite3
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from zero_agent.core.config import AgentConfig
from zero_agent.memory import journal
from zero_agent.memory.manager import MemoryManager, ProfileConflict
from zero_agent.tools.builtin.file import file_patch
from zero_agent.tools.registry import ToolRegistry


@pytest.fixture
def memory(tmp_path):
    manager = MemoryManager(str(tmp_path / "memory"), str(tmp_path / "workspace"))
    manager.init_memory()
    return manager


def test_profile_history_observes_real_bytes_and_undo_is_a_new_revision(memory):
    before = memory.read_user_profile()
    assert memory.history() == []
    saved = memory.save_user_profile("## Preferences\n- tea\n", memory.profile_revision())
    reopened = MemoryManager(memory.memory_dir)
    change, = reopened.history()
    assert change["path"] == "user_profile.md"
    assert (change["before"], change["after"]) == (before, "## Preferences\n- tea\n")
    assert change["source"] == "desktop" and change["created_at"] > 0
    assert change["undoable"] and isinstance(change["id"], str)
    reopened.undo(change["id"])
    assert memory.read_user_profile() == before
    assert memory.history(limit=1)[0]["source"] == "undo"
    with pytest.raises(ProfileConflict):
        memory.save_user_profile("stale", saved)
    with pytest.raises(ValueError, match="conflict"):
        memory.undo(change["id"])


def test_profile_writers_across_managers_do_not_lose_edits(memory):
    def append(index):
        other = MemoryManager(memory.memory_dir)
        other.mutate_user_profile(lambda text: text + f"- {index}\n")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append, range(8)))
    rows = memory.history()
    assert len(rows) == 8
    assert all(a["before"] == b["after"] for a, b in zip(rows, rows[1:]))
    assert sorted(memory.read_user_profile().splitlines()[-8:]) == [f"- {i}" for i in range(8)]


def test_external_edits_are_observed_and_never_clobbered(memory):
    path = Path(memory.memory_dir) / "global_mem.txt"
    original = path.read_bytes()
    path.write_bytes(b"new fact\r\n")
    change, = memory.history()
    assert change["path"] == path.name and change["source"] == "external"
    assert change["before"].encode() == original and change["after"] == "new fact\r\n"
    path.write_bytes(b"edited elsewhere")
    with pytest.raises(ValueError, match="conflict"):
        memory.undo(change["id"])
    assert path.read_bytes() == b"edited elsewhere"
    memory.undo(memory.history()[0]["id"])
    assert path.read_bytes() == b"new fact\r\n"


def test_edit_preserves_external_write_at_displacement(memory, monkeypatch):
    path = Path(memory.profile_path)
    original_rename = Path.rename
    memory.write_user_profile("ours")
    change, = memory.history()

    def rename(source, target):
        if source == path:
            source.write_text("external edit at publication")
        return original_rename(source, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(ValueError, match="conflict"):
        memory.undo(change["id"])
    assert path.read_text() == "external edit at publication"
    assert [row["source"] for row in memory.history()] == ["external", "user"]


@pytest.mark.skipif(os.name == "nt", reason="requires delete-sharing on an open editor handle")
def test_late_writer_retains_displaced_inode_after_undo(memory):
    path = Path(memory.profile_path)
    memory.write_user_profile("ours")
    change, = memory.history()

    with path.open("r+b") as editor:
        memory.undo(change["id"])
        editor.seek(0)
        editor.write(b"late external write\r\n")
        editor.truncate()
        editor.flush()
        assert path.read_bytes() == change["before"].encode()
        assert any(
            copy.read_bytes() == b"late external write\r\n"
            for copy in path.parent.glob(".memory-edit-*/old")
        )


def test_failed_metadata_commit_retains_publication_evidence(memory, monkeypatch):
    path = Path(memory.profile_path)

    class FailingCommit(sqlite3.Connection):
        def commit(self):
            if path.read_bytes() == b"published":
                raise sqlite3.OperationalError("metadata commit failed")
            return super().commit()

    connect = sqlite3.connect
    with monkeypatch.context() as fault:
        fault.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=FailingCommit, **kw))
        with pytest.raises(sqlite3.OperationalError, match="metadata commit failed"):
            memory.save_user_profile("published", task_id="t42")

    path.write_bytes(b"later editor")
    rows = MemoryManager(memory.memory_dir).history()
    assert [(row["source"], row["task_id"], row["after"]) for row in rows] == [
        ("external", "", "later editor"), ("desktop", "t42", "published"),
    ]


def test_old_sqlite_can_prepare_a_file_edit(memory, monkeypatch):
    class LegacySQLite(sqlite3.Connection):
        def execute(self, sql, *args):
            if "RETURNING" in sql.upper():
                raise sqlite3.OperationalError('near "RETURNING": syntax error')
            return super().execute(sql, *args)

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=LegacySQLite, **kw))
    memory.save_user_profile("compatible")
    change, = memory.history()
    assert change["after"] == "compatible"


def test_invalid_pending_metadata_keeps_existing_file_and_blocks_recovery(memory):
    path = Path(memory.profile_path)
    before = path.read_bytes()
    with sqlite3.connect(memory.preferences_path) as conn:
        conn.execute(
            "INSERT INTO memory_pending(target,operation,path,source,task_id) VALUES (?,?,?,?,?)",
            (path.name, "../out-of-memory", "", "", ""),
        )
        assert journal.has_pending_edits(conn)

    with pytest.raises(ValueError, match="invalid pending memory edit"):
        MemoryManager(memory.memory_dir).init_memory()
    assert path.read_bytes() == before
    with sqlite3.connect(memory.preferences_path) as conn:
        assert journal.has_pending_edits(conn)


def test_displaced_sensitive_edit_is_visible_to_passive_backup_guard(memory, monkeypatch):
    path = Path(memory.profile_path)
    original = "password: synthetic"
    memory.write_user_profile(original)
    mover = journal._move_exclusive

    def interrupted(source, target):
        if target == path:
            raise sqlite3.OperationalError("interrupted publication")
        return mover(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(journal, "_move_exclusive", interrupted)
        with pytest.raises(sqlite3.OperationalError):
            memory.write_user_profile("replacement")
    assert not path.exists()
    with sqlite3.connect(Path(memory.preferences_path).as_uri() + "?mode=ro", uri=True) as db:
        assert journal.has_pending_edits(db)
    assert not path.exists()
    memory.init_memory()
    assert path.read_text() == original
    with sqlite3.connect(memory.preferences_path) as db:
        assert not journal.has_pending_edits(db)


@pytest.mark.parametrize("replaced", [False, True])
def test_interrupted_exclusive_seed_creation_recovers_without_replacing_editor(
    tmp_path, monkeypatch, replaced,
):
    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "exclusive moves not supported")

    monkeypatch.setattr(journal, "_move_exclusive", unsupported)
    path = tmp_path / "user_profile.md"
    append = journal._append_seed_bytes

    def interrupt(fd, remaining):
        os.write(fd, remaining[:3])
        os.fsync(fd)
        raise OSError("interrupted seed write")

    manager = MemoryManager(str(tmp_path))
    with monkeypatch.context() as fault:
        fault.setattr(journal, "_append_seed_bytes", interrupt)
        with pytest.raises(OSError, match="interrupted seed write"):
            manager.init_memory()
    assert path.stat().st_size == 3
    if replaced:
        staged = tmp_path / "editor"
        staged.write_bytes(b"Keep my edits\r\n")
        staged.replace(path)
    MemoryManager(str(tmp_path)).init_memory()
    if replaced:
        assert path.read_bytes() == b"Keep my edits\r\n"
    else:
        assert b"## Preferences" in path.read_bytes()
    with sqlite3.connect(manager.preferences_path) as db:
        assert not journal.has_pending_edits(db)


def test_passive_history_sees_committed_wal_without_creating_quiescent_sidecars(memory):
    from contextlib import closing

    path = Path(memory.preferences_path)
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("BEGIN")
        writer.execute("SELECT count(*) FROM memory_changes").fetchone()
        memory.write_user_profile("committed in WAL")
        assert Path(str(path) + "-wal").stat().st_size > 0
        assert memory.history(observe=False)[0]["after"] == "committed in WAL"
        writer.rollback()

    files = {p.name: p.read_bytes() for p in path.parent.iterdir() if p.is_file()}
    assert path.name + "-wal" not in files and path.name + "-shm" not in files
    assert memory.history(observe=False)[0]["after"] == "committed in WAL"
    assert {p.name: p.read_bytes() for p in path.parent.iterdir() if p.is_file()} == files


@pytest.mark.parametrize("header", ["密钥：synthetic", "apiToken: synthetic", "machineAuthToken=synthetic"])
def test_localized_and_camelcase_credentials_are_excluded_from_agent_and_journal(memory, header):
    assert _tool(memory, "memory_profile", action="add", text=header)["status"] == "error"
    memory.write_user_profile(header)
    assert memory.history(observe=False) == []
    assert b"synthetic" not in Path(memory.preferences_path).read_bytes()


@pytest.mark.parametrize("key", ["sort_key", "report.sort_key", "keymap"])
def test_ordinary_preference_keys_have_editable_history(memory, key):
    assert _tool(memory, "memory_profile", action="set", key=key, value="title")["status"] == "success"
    change, = memory.history(observe=False)
    assert change["after"] == "title" and change["undoable"]
    memory.undo(change["id"])
    assert not memory.list_preferences()


def test_indented_fence_delimiter_does_not_expose_example_to_cleanup(memory):
    path = Path(memory.profile_path)
    example = b"   ```md\r\n    ```\r\n- code\r\n- code\r\n   ```\r\n"
    path.write_bytes(example + b"- note\n- note")
    memory.organize(dry_run=False)
    assert path.read_bytes() == example + b"- note"


def test_interrupted_publication_recovers_original_metadata(memory, monkeypatch):
    before = memory.read_user_profile()
    revision = memory.profile_revision()
    with monkeypatch.context() as fault:
        def interrupted(*args):
            raise sqlite3.OperationalError("simulated interruption before metadata commit")

        fault.setattr(journal, "_settle", interrupted)
        with pytest.raises(sqlite3.OperationalError):
            memory.save_user_profile("published bytes", revision, source="desktop", task_id="t42")

    reopened = MemoryManager(memory.memory_dir)
    assert reopened.read_user_profile() == "published bytes"
    assert reopened.history(observe=False) == []
    recovered, = reopened.history()
    assert (recovered["source"], recovered["task_id"], recovered["before"], recovered["after"]) == (
        "desktop", "t42", before, "published bytes",
    )
    assert reopened.profile_revision() != revision
    reopened.undo(recovered["id"])
    assert reopened.read_user_profile() == before


def test_interrupted_unpublished_edit_restores_displaced_file(memory, monkeypatch):
    memory.write_user_profile("current text")
    change, = memory.history()
    with monkeypatch.context() as fault:
        mover = journal._move_exclusive

        def interrupted(source, target):
            if target == Path(memory.profile_path):
                raise sqlite3.OperationalError("simulated stop after displacement")
            return mover(source, target)

        fault.setattr(journal, "_move_exclusive", interrupted)
        with pytest.raises(sqlite3.OperationalError):
            memory.write_user_profile("unpublished text")

    reopened = MemoryManager(memory.memory_dir)
    assert reopened.history() == [change]
    assert reopened.read_user_profile() == "current text"


def test_no_secret_snapshots_or_symlink_restores(memory, tmp_path):
    path = Path(memory.memory_dir) / "global_mem.txt"
    path.write_text("api_key: do-not-journal-this\n", encoding="utf-8")
    memory.write_user_profile("Authorization: Bearer not-for-history")
    assert memory.history() == []
    memory.write_user_profile("safe")
    path.write_text("safe", encoding="utf-8")
    assert memory.history() == []
    path.write_text("safe change", encoding="utf-8")
    change, = memory.history()
    outside = tmp_path / "outside"
    path.rename(outside)
    path.symlink_to(outside)
    with pytest.raises(ValueError):
        memory.undo(change["id"])
    assert path.is_symlink() and outside.read_text() == "safe change"
    for forbidden in (b"do-not-journal-this", b"not-for-history"):
        assert forbidden not in Path(memory.preferences_path).read_bytes()


@pytest.mark.parametrize("header", ['"Authorization": "synthetic"', "'Cookie': 'synthetic'",
                                     'credentials: "synthetic"'])
def test_serialized_credential_headers_create_a_history_barrier(memory, header):
    memory.write_user_profile("safe before")
    memory.write_user_profile(header)
    memory.write_user_profile("safe baseline")
    memory.write_user_profile("safe after")
    rows = memory.history()
    assert [(row["after"], row["undoable"]) for row in rows] == [
        ("safe after", True), ("safe before", False),
    ]
    assert b"synthetic" not in Path(memory.preferences_path).read_bytes()


def test_ordinary_words_with_credential_substrings_remain_editable(memory):
    text = "Ask the secretary about the token budget. Sort key: title."
    assert _tool(memory, "memory_profile", action="add", text=text)["status"] == "success"
    assert _tool(memory, "memory_profile", action="set", key="token_budget",
                 value="Use passwordless login")["status"] == "success"
    scope, profile = memory.history()
    assert profile["undoable"] and text in profile["after"]
    assert scope["after"] == "Use passwordless login"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_existing_preferences_storage_is_restricted_before_journaling(memory):
    db = Path(memory.preferences_path)
    db.chmod(0o644)
    # SQLite's persisted journal mode may leave this sidecar between writes.
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=PERSIST")
        conn.execute("UPDATE meta SET value = value + 1 WHERE key='profile_seq'")
    sidecar = db.with_name(db.name + "-journal")
    sidecar.touch(exist_ok=True)
    sidecar.chmod(0o644)
    MemoryManager(memory.memory_dir).write_user_profile("private history")
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    if sidecar.exists():
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "nt", reason="requires Windows file ACLs")
def test_windows_shared_legacy_database_refuses_new_snapshots(memory):
    path = Path(memory.preferences_path)
    subprocess.run(
        ["icacls", str(path), "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True,
    )
    original_db = path.read_bytes()
    original_profile = Path(memory.profile_path).read_bytes()
    with pytest.raises(ValueError, match="private Windows ACL"):
        MemoryManager(memory.memory_dir).save_user_profile("private history")
    assert path.read_bytes() == original_db
    assert Path(memory.profile_path).read_bytes() == original_profile


def test_read_only_history_does_not_observe_or_create_storage(tmp_path):
    manager = MemoryManager(str(tmp_path))
    Path(manager.profile_path).write_text("external baseline")
    assert manager.history(observe=False) == []
    assert not Path(manager.preferences_path).exists()
    manager.write_user_profile("ours")
    before = Path(manager.preferences_path).read_bytes()
    Path(manager.profile_path).write_text("external follow-up")
    row, = manager.history(observe=False)
    assert row["after"] == "ours" and not row["undoable"]
    with pytest.raises(ValueError, match="conflict"):
        manager.undo(row["id"])
    assert not manager.history(observe=False)[0]["undoable"]
    assert Path(manager.preferences_path).read_bytes() == before
    assert [row["after"] for row in manager.history()] == ["external follow-up", "ours"]


@pytest.mark.parametrize("native_rename", [True, False])
def test_memory_init_without_hardlinks(tmp_path, monkeypatch, native_rename):
    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "hard links not supported")

    monkeypatch.setattr(os, "link", unsupported)
    if not native_rename:
        monkeypatch.setattr(journal, "_rename_exclusive", unsupported)
    manager = MemoryManager(str(tmp_path))
    manager.init_memory()
    assert (tmp_path / "global_mem.txt").read_text() == "# [Global Memory - L2]\n"
    assert manager.history() == []
    if not native_rename and os.name != "nt":
        path = tmp_path / "global_mem.txt"
        before = path.read_bytes()
        with pytest.raises(ValueError, match="does not support safe memory edits"):
            manager.edit_from_tool(path.name, lambda _: "new fact", tool="file_patch", task_id="")
        MemoryManager(str(tmp_path)).init_memory()
        assert path.read_bytes() == before


def test_scope_changes_are_cas_guarded_and_restore_source(memory):
    rule = dict(scope="project_task", project_id="A", task_kind="report", key="group")
    memory.set_preference(key="group", value="person")
    v1 = memory.set_preference(**rule, value="risk", source="desktop")
    v2 = memory.set_preference(**rule, value="area", source="agent:t1",
                               expected_revision=v1.revision)
    row = memory.history(limit=1)[0]
    assert row["task_id"] == "t1" and row["path"].endswith("project:A+task:report/group")
    assert (row["before"], row["after"]) == ("risk", "area")
    memory.undo(row["id"])
    restored, = memory.resolve_preferences("A", "report")
    assert (restored.value, restored.source) == ("risk", "desktop")
    assert restored.revision > v2.revision
    assert memory.resolve_preferences("B", "report")[0].value == "person"
    memory.withdraw_preference(**rule, expected_revision=restored.revision)
    withdrawn = memory.history()[0]
    assert withdrawn["after"] is None
    memory.set_preference(**rule, value="risk", expected_revision=0)
    memory.withdraw_preference(**rule)
    with pytest.raises(ValueError, match="conflict"):
        memory.undo(withdrawn["id"])
    memory.undo(memory.history()[0]["id"])
    assert memory.resolve_preferences("A", "report")[0].value == "risk"


def test_scope_withdrawal_records_only_removed_rules(memory):
    scope = dict(scope="project", project_id="A")
    for key in ("format", "tone", "language"):
        memory.set_preference(**scope, key=key, value="original")
    memory.withdraw_scope_preferences(**scope, keep=["tone"])
    deleted = [change for change in memory.history() if change["after"] is None]
    assert {row["path"].split("/")[-1] for row in deleted} == {"format", "language"}
    for row in deleted:
        memory.undo(row["id"])
    assert {rule.key for rule in memory.list_preferences()} == {"format", "tone", "language"}


def _tool(memory, name, **args):
    cfg = AgentConfig(workspace_dir=memory.workspace_dir, memory_dir=memory.memory_dir,
                      extensions_home=str(Path(memory.memory_dir).parent / "home"))
    handler = SimpleNamespace(parent=SimpleNamespace(memory=memory),
                              task_contract=SimpleNamespace(task_id="task-17"))
    gen = ToolRegistry.with_builtins(cfg).get(name).handler(args, None, handler)
    with pytest.raises(StopIteration) as stopped:
        while True:
            next(gen)
    result = stopped.value.value
    return result if isinstance(result, dict) else result.data


def test_agent_file_changes_are_journalled_but_not_sops_or_workspace_files(memory):
    root = Path(memory.memory_dir)
    path = root / "global_mem.txt"
    assert _tool(memory, "file_write", path=str(path), mode="append",
                 content="fact one\n")["status"] == "success"
    assert _tool(memory, "file_patch", path="memory/global_mem.txt", old_content="one",
                 new_content="two")["status"] == "success"
    assert _tool(memory, "file_patch", path=str(path), old_content="one",
                 new_content="three")["status"] == "error"
    assert _tool(memory, "file_write", path=str(path), content="erase")["status"] == "error"
    assert _tool(memory, "file_write", path="global_mem.txt", content="workspace")["status"] == "success"
    assert _tool(memory, "file_write", path=str(root / "sops" / "extra.md"),
                 content="not journalled")["status"] == "success"
    newest, first = memory.history()
    assert newest["after"].endswith("fact two\n") and newest["before"] == first["after"]
    assert newest["source"] == "agent:file_patch" and newest["task_id"] == "task-17"
    memory.undo(newest["id"])
    assert path.read_text().endswith("fact one\n")
    assert (root / "sops" / "extra.md").read_text() == "not journalled"


@pytest.mark.parametrize("journalled", [False, True])
def test_multiline_patch_preserves_surrounding_newline_bytes(memory, tmp_path, journalled):
    path = Path(memory.memory_dir if journalled else tmp_path) / "global_mem.txt"
    path.write_bytes(b"head\nfirst\r\nsecond\r\nlast\rtail\n")
    result = file_patch(str(path), "first\nsecond\n", "new\nlines\n",
                        memory=memory if journalled else None)
    assert result["status"] == "success"
    assert path.read_bytes() == b"head\nnew\r\nlines\r\nlast\rtail\n"


def test_agent_profile_and_scope_mutations_share_task_metadata(memory):
    assert _tool(memory, "memory_profile", action="add", text="drink tea")["status"] == "success"
    assert _tool(memory, "memory_profile", action="set", key="tea", value="green")["status"] == "success"
    assert _tool(memory, "memory_profile", action="set", key="tea", value="black")["status"] == "error"
    revision = memory.list_preferences()[0].revision
    assert _tool(memory, "memory_profile", action="withdraw", key="tea",
                 expected_revision=revision)["status"] == "success"
    assert [row["task_id"] for row in memory.history()] == ["task-17"] * 3
    memory.set_preference(key="api_key", value="private-value")
    memory.set_preference(key="other", value="sk-fake-not-for-history")
    assert "private-value" not in json.dumps(memory.history())
    assert "not-for-history" not in json.dumps(memory.history())


def test_organize_preview_is_read_only_apply_is_idempotent_and_undoable(memory):
    root = Path(memory.memory_dir)
    path = root / "global_mem.txt"
    original = b"## A\r\n- tea\r\n- tea\r\n## B\r\n- tea\r\n```\r\n- x\r\n- x\r\n```\r\n"
    path.write_bytes(original)
    (root / "user_profile.md").write_text("password: fake\n- x\n- x\n")
    files = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
    preview = memory.organize()
    change, = preview["changes"]
    assert change["path"] == path.name and change["removed"] == 1
    assert preview["skipped"] == ["user_profile.md"] and "fake" not in json.dumps(preview)
    assert {p: p.read_bytes() for p in root.iterdir() if p.is_file()} == files
    assert memory.organize(dry_run=False)["changes"] == preview["changes"]
    assert path.read_bytes() == original.replace(b"- tea\r\n- tea", b"- tea")
    assert memory.organize(dry_run=False)["changes"] == []
    memory.undo(memory.history()[0]["id"])
    assert path.read_bytes() == original


def test_agent_duplicate_cleanup_is_automatic_and_reversible(memory):
    path = Path(memory.memory_dir) / "global_mem_insight.txt"
    before = path.read_bytes()
    _tool(memory, "file_write", path=str(path), mode="append", content="\n- fact\n- fact\n")
    row, = memory.history()
    assert (row["source"], row["task_id"]) == ("agent:file_write", "task-17")
    assert row["after"].count("- fact") == 1
    memory.undo(row["id"])
    assert path.read_bytes() == before
    assert memory.history()[0]["source"] == "undo"


def test_cleanup_protects_long_markdown_fences(memory):
    original = "````md\n```\n- x\n- x\n`````\n- tea\n- tea\n"
    Path(memory.profile_path).write_text(original)
    memory.organize(dry_run=False)
    assert memory.read_user_profile() == "````md\n```\n- x\n- x\n`````\n- tea\n"


def test_explicit_missing_config_refuses_memory_writes(memory, tmp_path, monkeypatch, capsys):
    from zero_agent.memory.commands import main

    memory.write_user_profile("- tea\n- tea\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZA_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    assert main(["organize", "--apply"]) == 2
    assert "configuration" in capsys.readouterr().err
    assert memory.read_user_profile() == "- tea\n- tea\n"


def test_memory_commands_use_configured_root_without_seeding(memory, tmp_path, monkeypatch, capsys):
    from zero_agent.memory.commands import main

    config = tmp_path / "config.yaml"
    config.write_text("memory_dir: memory\n")
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    memory.write_user_profile("- tea\n- tea\n")
    assert main(["organize", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"][0]["removed"] == 1
    assert memory.read_user_profile() == "- tea\n- tea\n"
    assert main(["organize", "--apply"]) == 0
    capsys.readouterr()
    assert main(["history", "--limit", "1", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["after"] == "- tea\n"
    assert main(["undo", row["id"]]) == 0
    assert memory.read_user_profile() == "- tea\n- tea\n"
    assert main(["undo", row["id"]]) != 0
    assert "conflict" in capsys.readouterr().err


def test_invalid_profile_transform_does_not_delete_user_data(memory):
    before = memory.read_user_profile()
    with pytest.raises(ValueError):
        memory.mutate_user_profile(lambda text: None)
    assert memory.read_user_profile() == before
    assert memory.history() == []


def test_cleanup_preserves_final_newline_style_tasks_and_secret_boundaries(memory):
    path = Path(memory.memory_dir) / "global_mem.txt"
    path.write_bytes(b"- [ ] call\n- [ ] call\n- fact\n- fact")
    memory.organize(dry_run=False)
    assert path.read_bytes() == b"- [ ] call\n- [ ] call\n- fact"
    assert _tool(memory, "memory_profile", action="set", key="password",
                 value="not-a-real-credential")["status"] == "error"
    assert not memory.list_preferences()


def test_concurrent_undo_only_one_writer_wins(memory):
    before = memory.read_user_profile()
    memory.write_user_profile("update")
    change, = memory.history()

    def restore(_):
        try:
            MemoryManager(memory.memory_dir).undo(change["id"])
        except ValueError as exc:
            assert "conflict" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(restore, range(2))) == [False, True]
    assert memory.read_user_profile() == before
