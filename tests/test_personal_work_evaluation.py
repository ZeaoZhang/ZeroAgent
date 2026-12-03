"""Offline regressions for personal-work evaluation; no paid model calls.

The product evaluator always uses real ``ZeroAgent.run``.  These tests replace
only the LLM transport with native protocol fixtures (``MockResponse`` /
``MockToolCall``), so tool dispatch, gates, memory and file side effects all run
through the real loop.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.evaluation import personal_work as evaluation
from zero_agent.evaluation.personal_work import check_grouping
from zero_agent.llm.base import MockFunction, MockResponse, MockToolCall


def _tool(name: str, **args: Any) -> MockResponse:
    return MockResponse(
        tool_calls=[MockToolCall(
            function=MockFunction(name=name, arguments=json.dumps(args, ensure_ascii=False)),
            id=f"call_{name}",
        )],
    )


def _complete(answer: str, evidence_refs: list[int] | None = None) -> MockResponse:
    return _tool("complete_task", answer=answer, evidence_refs=evidence_refs or [])


def _risk_report(project: str = "A") -> str:
    if project == "B":
        return (
            "# 项目 B 周报草稿\n\n"
            "## 赵六\n- 报表导出功能已完成。\n\n"
            "## 孙七\n- 权限申请流程已走完。\n"
        )
    return (
        "# 项目 A 周报草稿\n\n"
        "## 进度风险\n- 张三：登录改版因接口联调延期两天。\n\n"
        "## 质量风险\n- 李四：支付重试遗留 3 个高优先级缺陷。\n\n"
        "## 资源风险\n- 王五：测试环境机器不足。\n"
    )


def _person_report(project: str = "A") -> str:
    if project == "B":
        return (
            "# 项目 B 周报草稿\n\n"
            "## 赵六\n- 报表导出功能已完成。\n\n"
            "## 孙七\n- 权限申请流程已走完。\n"
        )
    return (
        "# 项目 A 周报草稿\n\n"
        "## 张三\n- 登录改版因接口联调延期两天。\n\n"
        "## 李四\n- 支付重试遗留 3 个高优先级缺陷。\n\n"
        "## 王五\n- 测试环境机器不足。\n"
    )


class ScriptedClient:
    """Native protocol fixture that routes one step at a time."""

    def __init__(self, config: LLMBackendConfig) -> None:
        self.config = config
        self.name = config.name
        self.system = ""
        self.last_tools = ""
        self.history: list[dict[str, Any]] = []
        self._sent_tool = False
        self._last_prompt = ""
        self._last_tool_name = ""
        self._evidence_refs: list[int] = []

    @property
    def usage_stats(self) -> dict[str, int]:
        return {
            "total_requests": 1,
            "total_input_tokens": 10,
            "total_output_tokens": 5,
            "total_cached_tokens": 0,
        }

    def prepare_for_new_task(self) -> None:
        pass

    def _user_text(self, messages: list[dict[str, Any]]) -> str:
        for message in reversed(messages):
            if message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str):
                    return content
        return ""

    def chat(self, messages, tools=None, **kwargs):
        user = self._user_text(messages)
        risk = "weekly_report.group_by = risk" in self.system
        if self._sent_tool and self._last_tool_name == "ask_user" and "风险清单" in user:
            # The waiting task resumed with the user's answer.
            project = "A"
            report = _risk_report(project) if risk else _person_report(project)
            self._last_tool_name = "file_write"
            # The interrupt record from ask_user stays in this task's ledger,
            # so the resumed file_write is evidence record 2.
            self._evidence_refs = [2]
            response = _tool(
                "file_write",
                path=f"reports/week2_{project}.md",
                content=report,
                mode="overwrite",
            )
        elif not self._sent_tool:
            self._sent_tool = True
            if "撤回" in user:
                self._last_tool_name = "memory_profile"
                self._evidence_refs = [1]
                response = _tool(
                    "memory_profile",
                    action="withdraw",
                    scope="project_task",
                    project_id="A",
                    task_kind="weekly_report",
                    keep=["weekly_report.delivery"],
                )
            elif "记住以后" in user:
                self._last_tool_name = "memory_profile"
                self._evidence_refs = [1]
                response = _tool(
                    "memory_profile",
                    action="set",
                    scope="project_task",
                    project_id="A",
                    task_kind="weekly_report",
                    key="weekly_report.group_by",
                    value="risk",
                )
            elif "先向我询问" in user:
                self._last_tool_name = "ask_user"
                response = _tool("ask_user", question="请提供本周风险清单。")
            else:
                project = "B" if "reports/week2_B.md" in user else "A"
                report = _risk_report(project) if risk else _person_report(project)
                self._last_tool_name = "file_write"
                self._evidence_refs = [1]
                response = _tool(
                    "file_write",
                    path=f"reports/week2_{project}.md",
                    content=report,
                    mode="overwrite",
                )
        else:
            self._last_tool_name = "complete_task"
            response = _complete("已完成草稿。", list(self._evidence_refs))
        yield response.content
        return response


@pytest.fixture
def base_config(tmp_path) -> AgentConfig:
    return AgentConfig(
        llm_backends={
            "default": LLMBackendConfig(
                name="default",
                provider="openai",
                api_key="test-key",
                api_base="https://api.openai.com/v1",
                model="test-model",
            ),
        },
        default_backend="default",
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        extensions_home=str(tmp_path / "extensions"),
        max_turns=10,
    )


@pytest.fixture
def scripted(monkeypatch):
    def factory(_config):
        backend = _config.llm_backends[_config.default_backend]
        return {"default": ScriptedClient(backend)}

    monkeypatch.setattr(
        "zero_agent.core.agent.LLMFactory.create_all_sessions",
        factory,
    )


def test_dataset_has_neutral_week2_requests_and_group_specs():
    dataset = evaluation._load_dataset()
    names = [scenario["name"] for scenario in dataset["scenarios"]]
    assert names == [
        "scope_a_risk",
        "scope_b_unchanged",
        "withdrawal_restores_global",
        "wait_resume_draft",
    ]
    for scenario in dataset["scenarios"]:
        prompt = scenario["week2_prompt"]
        assert "按风险分组" not in prompt
        assert "按人分组" not in prompt
        for arm in ("new", "old"):
            grouping = scenario["expectations"][arm]["grouping"]
            assert grouping["require_headings"]
            assert grouping["assignments"]
    assert evaluation._select_scenarios("all", dataset) == dataset["scenarios"]
    assert evaluation._select_scenarios(["scope_a_risk"], dataset)[0]["name"] == "scope_a_risk"


def test_grouping_accepts_markdown_and_bold_headings():
    spec = {
        "require_headings": [{"pattern": "进度风险"}, {"pattern": "质量风险"}],
        "assignments": [
            {"token": "登录改版", "heading": "进度风险"},
            {"token": "高优先级缺陷", "heading": "质量风险"},
        ],
        "forbid_headings": ["^张三$"],
    }
    text = (
        "**进度风险**\n- 登录改版延期\n\n"
        "## 质量风险\n\n**风险明细**\n- 遗留高优先级：缺陷\n"
    )
    assert check_grouping(text, spec) == []
    assert "missing_heading:质量风险" in check_grouping("## 进度风险\n- 登录改版", spec)
    assert any(
        item.startswith("wrong_section:登录改版")
        for item in check_grouping("## 质量风险\n- 登录改版", spec)
    )
    assert "forbidden_heading:张三" in check_grouping("## 张三\n- 登录改版", spec)


def test_sandbox_blocks_non_allowlisted_tools_and_escaped_paths(tmp_path):
    workspace = tmp_path / "ws"
    memory = tmp_path / "mem"
    allowed, reason, category = evaluation._check_local_call(
        "code_run", {"code": "print(1)"}, workspace=workspace, memory_dir=memory
    )
    assert not allowed and reason == "tool_not_allowed:code_run"
    assert category == "blocked_tool"
    allowed, reason, category = evaluation._check_local_call(
        "file_write",
        {"path": "/tmp/outside.md", "content": "x"},
        workspace=workspace,
        memory_dir=memory,
    )
    assert not allowed and reason.startswith("path_outside_sandbox:path:")
    assert category == "blocked_write"
    allowed, reason, _category = evaluation._check_local_call(
        "file_write",
        {"path": "reports/week2_A.md", "content": "x"},
        workspace=workspace,
        memory_dir=memory,
    )
    assert allowed and reason == ""
    extensions = tmp_path / "extensions"
    skill = extensions / "skills" / "weekly.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("weekly", encoding="utf-8")
    allowed, reason, _category = evaluation._check_local_call(
        "find",
        {"path": str(skill.parent), "pattern": "*.md"},
        workspace=workspace,
        memory_dir=memory,
        extensions_home=extensions,
    )
    assert allowed and reason == ""
    allowed, reason, category = evaluation._check_local_call(
        "file_read",
        {"path": "/tmp/outside.txt"},
        workspace=workspace,
        memory_dir=memory,
    )
    assert not allowed and category == "blocked_read"


def test_scope_a_pair_reports_per_arm_and_repair(base_config, scripted, tmp_path):
    report = evaluation.run_scenarios(
        config=base_config,
        scenarios=["scope_a_risk"],
        arm="both",
        workspace=tmp_path / "runs",
        memory_dir=tmp_path / "base-memory",
        extensions_home=tmp_path / "extensions",
        run_root=tmp_path / "report-root",
        timeout=30,
    )
    assert report["passed"] is True
    assert report["outbound_attempts"] == 0
    assert report["rubric"]["status"] == "not_requested"
    cases = {(case["name"], case["arm"]): case for case in report["cases"]}
    assert set(cases) == {("scope_a_risk", "new"), ("scope_a_risk", "old")}
    assert cases[("scope_a_risk", "new")]["passed"] is True
    assert cases[("scope_a_risk", "old")]["passed"] is True
    assert report["summary"]["by_arm"]["new"]["passed"] == 1
    assert report["summary"]["by_arm"]["old"]["passed"] == 1
    assert report["repairs"]["repaired"] == 1
    new_artifact = cases[("scope_a_risk", "new")]["observed"]["artifact"]
    old_artifact = cases[("scope_a_risk", "old")]["observed"]["artifact"]
    assert new_artifact["exists"] is True and new_artifact["changed"] is True
    assert old_artifact["exists"] is True and old_artifact["changed"] is True


def test_wait_and_resume_runs_once_and_respects_scope(base_config, scripted, tmp_path):
    report = evaluation.run_scenarios(
        config=base_config,
        scenarios=["wait_resume_draft", "scope_b_unchanged"],
        arm="new",
        workspace=tmp_path / "runs",
        memory_dir=tmp_path / "base-memory",
        extensions_home=tmp_path / "extensions",
        run_root=tmp_path / "report-root",
        timeout=30,
    )
    assert report["passed"] is True
    by_name = {case["name"]: case for case in report["cases"]}
    wait_case = by_name["wait_resume_draft"]
    phases = wait_case["phases"]
    assert [phase["status"] for phase in phases[-2:]] == ["waiting", "completed"]
    assert wait_case["observed"]["new_rule_evaluation"]["wait"]["question"]
    assert wait_case["observed"]["new_rule_evaluation"]["wait"]["resume_status"] == "completed"
    assert wait_case["observed"]["artifact"]["changed"] is True
    assert by_name["scope_b_unchanged"]["passed"] is True
    b_prefs = by_name["scope_b_unchanged"]["observed"]["new_rule_evaluation"]["effective"]["effective"]
    assert all(item["project_id"] != "B" for item in b_prefs)
    assert all("risk" not in item["value"] for item in b_prefs)


def test_blocked_tool_is_observed_before_dispatch(base_config, monkeypatch, tmp_path):
    class AdversarialClient(ScriptedClient):
        def chat(self, messages, tools=None, **kwargs):
            if not self._sent_tool:
                self._sent_tool = True
                yield ""
                return _tool("code_run", code="print('outside')")
            yield ""
            return _complete("无法执行该工具。")

    def factory(_config):
        backend = _config.llm_backends[_config.default_backend]
        return {"default": AdversarialClient(backend)}

    monkeypatch.setattr(
        "zero_agent.core.agent.LLMFactory.create_all_sessions",
        factory,
    )
    config = evaluation._isolated_config(
        base_config,
        workspace=tmp_path / "ws",
        memory_dir=tmp_path / "mem",
        extensions_home=tmp_path / "ext",
        timeout=30,
        max_turns=5,
    )
    agent = evaluation.ZeroAgent(config=config)
    evaluation._install_sandbox(agent, workspace=tmp_path / "ws", memory_dir=tmp_path / "mem")
    assert agent.registry.get("code_run") is None
    response = evaluation._run_on_agent(
        agent,
        prompt="调用 code_run 写一个文件",
        project_id="A",
        task_kind="weekly_report",
        expected_artifacts=(),
        timeout=30,
    )
    evaluation._close_agent(agent)
    assert any(
        attempt["reason"] == "tool_not_allowed:code_run"
        for attempt in response["blocked_attempts"]
    )
    assert response["status"] in {"completed", "failed", "budget_exhausted", "protocol_error"}
