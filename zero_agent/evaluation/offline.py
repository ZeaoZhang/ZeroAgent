"""Deterministic memory and prompt regressions. Never run a model or a release gate."""

from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from zero_agent.evaluation.personal_work import _load_dataset, check_grouping
from zero_agent.memory.manager import MemoryManager, ProfileConflict
from zero_agent.memory.preferences import PreferenceConflict


_GROUP = "weekly_report.group_by"
_SCOPE = {"scope": "project_task", "project_id": "A", "task_kind": "weekly_report"}
_DELIVERY = "weekly_report.delivery"
_REPORTS = ("scope_a_risk", "scope_b_unchanged", "withdrawal_restores_global")
_RISK_DRAFT = """# 项目 A 周报草稿
## 进度风险
- 张三：登录改版因第三方接口联调未完成，延期两天。
## 质量风险
- 李四：支付重试逻辑已上线，遗留 3 个高优先级缺陷待修复。
## 资源风险
- 王五：测试环境机器不足，两个端到端用例无法并行执行。
"""


def _case(name: str, expected: dict, observed: dict) -> dict:
    failures = [key for key, value in expected.items() if observed[key] != value]
    return {
        "name": name, "passed": not failures, "failures": failures,
        "expected": expected, "observed": observed,
    }


def _group(manager: MemoryManager, project: str, task: str) -> str | None:
    rules = manager.resolve_preferences(project, task)
    return next((rule.value for rule in rules if rule.key == _GROUP), None)


def _exercise_memory(root: Path) -> list[dict]:
    def session() -> MemoryManager:
        return MemoryManager(str(root / "memory"), str(root / "workspace"))

    editor = session()
    editor.init_memory()
    old = "Prefer verbose summaries"
    new = "Prefer concise summaries"
    keep = "Use metric units"
    revision = editor.save_user_profile(f"- {old}\n- {keep}\n")
    other = session()
    other.save_user_profile(f"- {new}\n- {keep}\n", expected_revision=revision)
    rejected = False
    try:
        editor.save_user_profile(old, expected_revision=revision)
    except ProfileConflict:
        rejected = True
    prompt = session().get_global_memory_context()
    cases = [_case("profile_correction", {
        "stale_write_rejected": True, "corrected_in_prompt": True, "stale_in_prompt": False,
    }, {
        "stale_write_rejected": rejected, "corrected_in_prompt": new in prompt,
        "stale_in_prompt": old in prompt,
    })]

    editor.mutate_user_profile(lambda text: text.replace(f"- {new}\n", ""))
    fresh = session()
    prompt = fresh.get_global_memory_context()
    cases.append(_case("forget", {
        "in_profile": False, "in_prompt": False, "retained_unrelated": True,
    }, {
        "in_profile": new in fresh.read_user_profile(), "in_prompt": new in prompt,
        "retained_unrelated": keep in prompt,
    }))

    editor.set_preference(key=_GROUP, value="person")
    prior = editor.set_preference(**_SCOPE, key=_GROUP, value="team")
    other.set_preference(**_SCOPE, key=_GROUP, value="risk", expected_revision=prior.revision)
    rejected = False
    try:
        editor.set_preference(**_SCOPE, key=_GROUP, value="team", expected_revision=prior.revision)
    except PreferenceConflict:
        rejected = True
    fresh = session()
    cases.append(_case("scope_correction", {
        "stale_write_rejected": True, "weekly_report": "risk", "other_task": "person",
        "other_project": "person",
    }, {
        "stale_write_rejected": rejected, "weekly_report": _group(fresh, "A", "weekly_report"),
        "other_task": _group(fresh, "A", "meeting"),
        "other_project": _group(fresh, "B", "weekly_report"),
    }))
    return cases


def _reports(root: Path, dataset: dict, drafts: dict[str, str]) -> list[dict]:
    """Score supplied drafts or local fixtures, not purported agent completions."""
    scenarios = {case["name"]: case for case in dataset["scenarios"]}
    manager = MemoryManager(str(root / "memory"), str(root / "workspace"))
    manager.set_preference(**_SCOPE, key=_DELIVERY, value="draft")
    cases = []
    for name in _REPORTS:
        scenario = scenarios[name]
        withdrawn = name == "withdrawal_restores_global"
        if withdrawn:
            manager.withdraw_scope_preferences(**_SCOPE, keep=[_DELIVERY])
        project, task = scenario["project_id"], scenario["task_kind"]
        effective = {p.key: p.value for p in manager.resolve_preferences(project, task)}
        prompt = manager.get_global_memory_context(project, task)
        expected_group = "risk" if name == "scope_a_risk" else "person"
        grouping = effective.get(_GROUP)
        # The supplied materials are already organized by owner.
        fixture = _RISK_DRAFT if grouping == "risk" else next(iter(scenario["materials"].values()))
        draft = drafts.get(name, fixture)
        errors = check_grouping(draft, scenario["expectations"]["new"]["grouping"])
        cases.append(_case(name, {
            "group_by": expected_group, "delivery": "draft" if project == "A" else None,
            "stored_override": not withdrawn, "in_prompt": True, "grouping_errors": [],
            "stale": False,
        }, {
            "group_by": grouping, "delivery": effective.get(_DELIVERY),
            "stored_override": any(
                p.key == _GROUP and p.scope == "project_task" for p in manager.list_preferences()
            ),
            "in_prompt": f"{_GROUP} = {expected_group}" in prompt,
            "source": "supplied" if name in drafts else "fixture",
            "artifact_sha256": hashlib.sha256(draft.encode()).hexdigest(),
            "grouping_errors": errors,
            "stale": draft.strip() in {v.strip() for v in scenario["stale_artifacts"].values()},
        }))
    return cases


def run_offline(*, drafts: dict[str, str] | None = None) -> dict[str, Any]:
    """Return a JSON-safe regression report without reading the user's environment."""
    with TemporaryDirectory(prefix="zero-agent-eval-") as directory:
        drafts = drafts or {}
        if drafts.keys() - set(_REPORTS):
            raise ValueError("--draft requires one of " + ", ".join(_REPORTS))
        dataset = _load_dataset()
        cases = _exercise_memory(Path(directory))
        cases.extend(_reports(Path(directory), dataset, drafts))
    passed = sum(case["passed"] for case in cases)
    return {
        "report_version": 1, "mode": "offline", "passed": passed == len(cases), "cases": cases,
        "dataset_sha256": dataset["_sha256"],
        "summary": {"total": len(cases), "passed": passed, "failed": len(cases) - passed},
    }
