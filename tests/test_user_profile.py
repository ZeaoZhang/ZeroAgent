"""Tests for the user profile file and the memory_profile tool."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.memory.manager import MemoryManager, ProfileConflict
from zero_agent.memory.preferences import (
    PreferenceConflict,
    PreferenceNotFound,
)
from zero_agent.tools.registry import ToolRegistry


def _config(tmp_path) -> AgentConfig:
    return AgentConfig(
        llm_backends={
            "default": LLMBackendConfig(
                name="default",
                provider="openai",
                api_key="test",
                api_base="https://x",
                model="m",
            )
        },
        workspace_dir=str(tmp_path / "ws"),
        memory_dir=str(tmp_path / "mem"),
    )


def _manager(tmp_path) -> MemoryManager:
    manager = MemoryManager(
        memory_dir=str(tmp_path / "mem"),
        workspace_dir=str(tmp_path / "ws"),
    )
    manager.init_memory()
    return manager


def _run(tool, args):
    gen = tool.handler(args, None, None)
    while True:
        try:
            next(gen)
        except StopIteration as stop:
            return stop.value


def test_init_memory_seeds_user_profile(tmp_path) -> None:
    manager = _manager(tmp_path)

    text = manager.read_user_profile()

    assert "## Preferences" in text
    assert "## Relationships" in text
    assert "## Commitments" in text


def test_init_memory_keeps_existing_profile(tmp_path) -> None:
    manager = _manager(tmp_path)
    manager.write_user_profile("# User Profile\n\n## Preferences\n- 喜欢黑咖啡\n")

    manager.init_memory()

    assert "- 喜欢黑咖啡" in manager.read_user_profile()


def test_profile_roundtrip_and_limits(tmp_path) -> None:
    manager = _manager(tmp_path)

    manager.write_user_profile("# User Profile\n\n## Preferences\n- 少糖\n")
    assert manager.read_user_profile() == "# User Profile\n\n## Preferences\n- 少糖\n"

    with pytest.raises(ValueError):
        manager.write_user_profile("bad\x00profile")

    with pytest.raises(ValueError):
        manager.write_user_profile("x" * 40000)


def test_memory_context_injects_user_profile(tmp_path) -> None:
    manager = _manager(tmp_path)
    manager.write_user_profile("# User Profile\n\n## Preferences\n- 喜欢黑咖啡\n")

    context = manager.get_global_memory_context()

    assert "[User Profile]" in context
    assert "- 喜欢黑咖啡" in context


def test_memory_context_skips_empty_profile(tmp_path) -> None:
    manager = _manager(tmp_path)
    manager.write_user_profile("\n\n")

    assert "[User Profile]" not in manager.get_global_memory_context()


def test_memory_profile_tool_add_remove_list(tmp_path) -> None:
    registry = ToolRegistry.with_builtins(_config(tmp_path))
    tool = registry.get("memory_profile")
    assert tool is not None

    assert _run(tool, {"action": "add", "text": "喜欢黑咖啡"}) == {
        "status": "success",
        "added": True,
    }
    profile = (tmp_path / "mem" / "user_profile.md").read_text(encoding="utf-8")
    assert profile.count("- 喜欢黑咖啡") == 1

    _run(tool, {"action": "add", "text": "喜欢黑咖啡"})
    profile = (tmp_path / "mem" / "user_profile.md").read_text(encoding="utf-8")
    assert profile.count("- 喜欢黑咖啡") == 1

    _run(tool, {"action": "add", "text": "妈妈生日 5/1", "section": "Commitments"})
    listed = _run(tool, {"action": "list"})["profile"]
    assert "- 喜欢黑咖啡" in listed
    assert "## Commitments\n\n- 妈妈生日 5/1" in listed

    assert _run(tool, {"action": "remove", "text": "喜欢黑咖啡"}) == {
        "status": "success",
        "removed": True,
    }
    assert "- 喜欢黑咖啡" not in _run(tool, {"action": "list"})["profile"]

    assert _run(tool, {"action": "remove", "text": "不存在"}) == {
        "status": "error",
        "msg": "line not found",
    }


def test_memory_profile_sections_are_independent(tmp_path) -> None:
    tool = ToolRegistry.with_builtins(_config(tmp_path)).get("memory_profile")
    text = "每周健身三次"

    _run(tool, {"action": "add", "text": text, "section": "Preferences"})
    _run(tool, {"action": "add", "text": text, "section": "Commitments"})

    profile_path = tmp_path / "mem" / "user_profile.md"
    profile = profile_path.read_text(encoding="utf-8")
    assert profile.count(f"- {text}") == 2

    assert _run(
        tool, {"action": "remove", "text": text, "section": "Commitments"},
    ) == {"status": "success", "removed": True}

    profile = profile_path.read_text(encoding="utf-8")
    assert profile.count(f"- {text}") == 1
    preferences = profile.split("## Commitments")[0]
    assert f"- {text}" in preferences

    assert _run(
        tool, {"action": "remove", "text": text, "section": "Commitments"},
    ) == {"status": "error", "msg": "line not found"}


def test_write_user_profile_is_atomic_under_concurrency(tmp_path) -> None:
    import os
    import threading

    manager = _manager(tmp_path)
    payloads = [f"payload-{index}-" + "x" * 8192 for index in range(8)]
    barrier = threading.Barrier(len(payloads))
    errors: list[BaseException] = []

    def write(payload: str) -> None:
        try:
            barrier.wait()
            manager.write_user_profile(payload)
        except BaseException as exc:  # noqa: BLE001 - 收集给主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=write, args=(payload,)) for payload in payloads
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert manager.read_user_profile() in payloads
    leftovers = [name for name in os.listdir(manager.memory_dir) if name.endswith(".tmp")]
    assert leftovers == []


def test_memory_profile_tool_validates_input(tmp_path) -> None:
    tool = ToolRegistry.with_builtins(_config(tmp_path)).get("memory_profile")

    assert _run(tool, {"action": "add"}) == {
        "status": "error",
        "msg": "text is required",
    }
    assert _run(tool, {"action": "add", "text": "x", "section": "Nope"}) == {
        "status": "error",
        "msg": "unknown section: Nope",
    }
    assert _run(tool, {"action": "explode"}) == {
        "status": "error",
        "msg": "unknown action: explode",
    }


def _seed_path(manager: MemoryManager, name: str) -> Path:
    return Path(manager.memory_dir) / "sops" / name


def test_unedited_legacy_seed_is_upgraded(tmp_path, monkeypatch) -> None:
    """Installs seeded by an older release must receive the new SOP text."""
    import hashlib

    from zero_agent.memory import manager as manager_module

    manager = _manager(tmp_path)
    legacy = b"# Plan Mode SOP\n\ncode_run({'inline_eval': True, ...})\n"
    _seed_path(manager, "plan_sop.md").write_bytes(legacy)
    monkeypatch.setattr(
        manager_module,
        "_LEGACY_SEED_SHA256",
        {"plan_sop.md": frozenset({hashlib.sha256(legacy).hexdigest()})},
    )

    manager.init_memory()

    upgraded = _seed_path(manager, "plan_sop.md").read_text(encoding="utf-8")
    assert "inline_eval" not in upgraded
    assert "enter_plan_mode(" in upgraded


def test_user_edited_seed_is_preserved(tmp_path) -> None:
    manager = _manager(tmp_path)
    custom = "# 我的计划 SOP\n\n用户自己写的流程\n"
    _seed_path(manager, "plan_sop.md").write_text(custom, encoding="utf-8")

    manager.init_memory()

    assert _seed_path(manager, "plan_sop.md").read_text(encoding="utf-8") == custom


def test_shipped_seed_hashes_cover_migrated_sops() -> None:
    from zero_agent.memory import manager as manager_module

    assert set(manager_module._LEGACY_SEED_SHA256) == {
        "plan_sop.md",
        "autonomous_operation_sop.md",
        "memory_management_sop.md",
    }
    for hashes in manager_module._LEGACY_SEED_SHA256.values():
        assert hashes
    assert "2d5e3810511b02bf01413c308db756761928adb06b2dc37f45846b27b24c4894" in (
        manager_module._LEGACY_SEED_SHA256["plan_sop.md"]
    )
    assert "fb8a38b1cf5c10a10d937783139ef493a4f252092f08edc0564deac23fc668e0" in (
        manager_module._LEGACY_SEED_SHA256["memory_management_sop.md"]
    )


# ─── scoped preferences ────────────────────────────────────────────────────

def _resolved(manager: MemoryManager, project_id: str, task_kind: str) -> dict:
    return {
        pref.key: pref.value
        for pref in manager.resolve_preferences(project_id, task_kind)
    }


def test_project_task_override_is_isolated_from_other_projects_and_tasks(
    tmp_path,
) -> None:
    manager = _manager(tmp_path)
    manager.set_preference(
        scope="global", key="weekly_report.group_by", value="person",
    )
    manager.set_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key="weekly_report.group_by",
        value="risk",
    )

    assert _resolved(manager, "A", "weekly_report")["weekly_report.group_by"] == "risk"
    assert _resolved(manager, "B", "weekly_report")["weekly_report.group_by"] == "person"
    # Project A's other documents keep the global rule.
    assert _resolved(manager, "A", "status_report")["weekly_report.group_by"] == "person"


def test_precedence_is_project_task_then_project_then_task_then_global(
    tmp_path,
) -> None:
    manager = _manager(tmp_path)
    key = "weekly_report.group_by"
    manager.set_preference(scope="global", key=key, value="global")
    manager.set_preference(
        scope="task", task_kind="weekly_report", key=key, value="task",
    )
    assert _resolved(manager, "A", "weekly_report")[key] == "task"
    manager.set_preference(
        scope="project", project_id="A", key=key, value="project",
    )
    assert _resolved(manager, "A", "weekly_report")[key] == "project"
    manager.set_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key=key,
        value="project_task",
    )
    assert _resolved(manager, "A", "weekly_report")[key] == "project_task"


def test_withdrawing_exception_restores_global_rule(tmp_path) -> None:
    manager = _manager(tmp_path)
    key = "weekly_report.group_by"
    manager.set_preference(scope="global", key=key, value="person")
    created = manager.set_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key=key,
        value="risk",
    )

    manager.withdraw_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key=key,
        expected_revision=created.revision,
    )

    assert _resolved(manager, "A", "weekly_report")[key] == "person"
    with pytest.raises(PreferenceNotFound):
        manager.withdraw_preference(
            scope="project_task",
            project_id="A",
            task_kind="weekly_report",
            key=key,
        )


def test_withdrawing_scope_removes_sibling_rules_but_keeps_explicit_ones(tmp_path) -> None:
    manager = _manager(tmp_path)
    for key, value in (
        ("weekly_report.group_by", "risk"),
        ("weekly_report.risk_categories", "进度风险,质量风险,资源风险"),
        ("weekly_report.delivery", "draft_only"),
    ):
        manager.set_preference(
            scope="project_task",
            project_id="A",
            task_kind="weekly_report",
            key=key,
            value=value,
        )
    manager.set_preference(
        scope="project_task",
        project_id="B",
        task_kind="weekly_report",
        key="weekly_report.group_by",
        value="risk",
    )

    removed = manager.withdraw_scope_preferences(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        keep=["weekly_report.delivery"],
    )

    assert {pref.key for pref in removed} == {
        "weekly_report.group_by", "weekly_report.risk_categories",
    }
    remaining = {(pref.project_id, pref.key) for pref in manager.list_preferences()}
    assert remaining == {
        ("A", "weekly_report.delivery"), ("B", "weekly_report.group_by"),
    }


def test_long_legacy_profile_does_not_hide_scoped_rule(tmp_path) -> None:
    manager = _manager(tmp_path)
    manager.write_user_profile(
        "# User Profile\n\n## Preferences\n"
        + "- legacy filler\n" * 500
        + "\nTAIL-MARKER\n"
    )
    manager.set_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key="weekly_report.group_by",
        value="risk",
    )

    context = manager.get_global_memory_context("A", "weekly_report")

    assert "[Scoped Preferences] (effective for this task)" in context
    assert "weekly_report.group_by = risk" in context
    assert context.index("[Scoped Preferences]") < context.index("[User Profile]")
    assert "TAIL-MARKER" not in context  # legacy text still truncated as before


def test_scoped_preferences_persist_across_reopen(tmp_path) -> None:
    manager = _manager(tmp_path)
    manager.set_preference(
        scope="project_task",
        project_id="A",
        task_kind="weekly_report",
        key="weekly_report.group_by",
        value="risk",
    )

    reopened = MemoryManager(
        memory_dir=str(tmp_path / "mem"),
        workspace_dir=str(tmp_path / "ws"),
    )
    reopened.init_memory()

    rules = reopened.list_preferences()
    assert len(rules) == 1
    assert rules[0].value == "risk"
    assert rules[0].scope_token == "project:A+task:weekly_report"


def test_stale_preference_revision_conflicts_even_after_delete_recreate(
    tmp_path,
) -> None:
    manager = _manager(tmp_path)
    key = "weekly_report.group_by"
    first = manager.set_preference(
        scope="project", project_id="A", key=key, value="person",
        expected_revision=0,
    )
    with pytest.raises(PreferenceConflict):
        manager.set_preference(
            scope="project", project_id="A", key=key, value="risk",
            expected_revision=0,
        )

    manager.withdraw_preference(
        scope="project", project_id="A", key=key,
        expected_revision=first.revision,
    )
    recreated = manager.set_preference(
        scope="project", project_id="A", key=key, value="risk",
        expected_revision=0,
    )
    assert recreated.revision > first.revision
    # The old client still holds the first revision; it must not delete the
    # recreated rule.
    with pytest.raises(PreferenceConflict):
        manager.withdraw_preference(
            scope="project", project_id="A", key=key,
            expected_revision=first.revision,
        )
    assert _resolved(manager, "A", "weekly_report")[key] == "risk"


def test_profile_revision_detects_concurrent_and_delete_recreate_writes(
    tmp_path,
) -> None:
    manager = _manager(tmp_path)
    manager.write_user_profile("# User Profile\n\n## Preferences\n- 咖啡\n")
    stale_revision = manager.profile_revision()

    manager.write_user_profile("# User Profile\n\n## Preferences\n- 茶\n")
    with pytest.raises(ProfileConflict):
        manager.save_user_profile(
            "# User Profile\n\n## Preferences\n- 咖啡\n", stale_revision,
        )
    assert "- 茶" in manager.read_user_profile()

    # Delete then recreate the byte-identical text: the monotonic sequence
    # still changes the revision, so the old editor cannot overwrite.
    manager.write_user_profile("")
    manager.write_user_profile("# User Profile\n\n## Preferences\n- 咖啡\n")
    assert manager.profile_revision() != stale_revision
    with pytest.raises(ProfileConflict):
        manager.save_user_profile(
            "# User Profile\n\n## Preferences\n- 覆盖\n", stale_revision,
        )


def test_memory_profile_tool_set_withdraw_scoped(tmp_path) -> None:
    registry = ToolRegistry.with_builtins(_config(tmp_path))
    tool = registry.get("memory_profile")
    handler = SimpleNamespace(
        task_contract=SimpleNamespace(
            project_id="A", task_kind="weekly_report", task_id="t1",
        ),
        parent=None,
    )

    def run(args):
        gen = tool.handler(args, None, handler)
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                return stop.value

    assert run({
        "action": "set", "scope": "global",
        "key": "weekly_report.group_by", "value": "person",
    })["status"] == "success"
    created = run({
        "action": "set", "scope": "project_task",
        "key": "weekly_report.group_by", "value": "risk",
    })
    assert created["status"] == "success"
    assert created["preference"]["scope_token"] == (
        "project:A+task:weekly_report"
    )
    assert created["preference"]["source"] == "agent:t1"

    listed = run({"action": "list"})
    assert listed["status"] == "success"
    assert listed["effective"][0]["value"] == "risk"

    stale = run({
        "action": "set", "scope": "project_task",
        "key": "weekly_report.group_by", "value": "person",
        "expected_revision": created["preference"]["revision"] + 1,
    })
    assert stale["status"] == "error"
    assert "preference conflict" in stale["msg"]

    withdrawn = run({
        "action": "withdraw", "scope": "project_task",
        "key": "weekly_report.group_by",
        "expected_revision": created["preference"]["revision"],
    })
    assert withdrawn["status"] == "success"
    assert run({"action": "list"})["effective"][0]["value"] == "person"


def test_memory_profile_tool_validates_scope_and_key(tmp_path) -> None:
    tool = ToolRegistry.with_builtins(_config(tmp_path)).get("memory_profile")

    def run(args):
        gen = tool.handler(args, None, None)
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                return stop.value

    assert run({"action": "set"}) == {
        "status": "error", "msg": "key is required",
    }
    assert run({
        "action": "set", "key": "k", "value": "v", "scope": "project",
    })["status"] == "error"
    message = run({
        "action": "set", "key": "k", "value": "v", "scope": "project",
    })["msg"]
    assert "project_id" in message
    assert run({
        "action": "withdraw", "scope": "project_task",
        "project_id": "A", "task_kind": "weekly_report", "key": "missing",
    })["status"] == "error"
