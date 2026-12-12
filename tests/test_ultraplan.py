"""Tests for Phase 4 assets — SOPs, UltraPlan, goal mode, packaging."""

import os
import subprocess
import time
from pathlib import Path

import pytest


def test_ultraplan_sop_contains_keyword():
    """ultraplan_sop.md contains 'UltraPlan' keyword."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "zero_agent", "assets", "memory_seed", "sops", "ultraplan_sop.md",
    )
    content = open(path, encoding="utf-8").read()
    assert "UltraPlan" in content
    # Should reference the ZA import path
    assert "zero_agent.assets.ga_ultraplan" in content


def test_project_mode_sop_contains_keyword():
    """project_mode_sop.md contains 'PROJECT MODE' reference."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "zero_agent", "assets", "memory_seed", "sops", "project_mode_sop.md",
    )
    content = open(path, encoding="utf-8").read()
    assert "Project Mode" in content


def test_computer_use_contains_macos():
    """computer_use.md contains 'macOS' section."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "zero_agent", "assets", "memory_seed", "sops", "computer_use.md",
    )
    content = open(path, encoding="utf-8").read()
    assert "macOS" in content
    assert "zero_agent.utils.macljqctrl" in content


def test_ultraplan_py_imports():
    """ga_ultraplan.py has __all__ with plan, phase, parallel, mapchain."""
    from zero_agent.assets.ga_ultraplan import __all__ as up_all
    assert "plan" in up_all
    assert "phase" in up_all
    assert "parallel" in up_all
    assert "mapchain" in up_all

def test_ultraplan_subagent_propagates_config_and_keeps_logs(monkeypatch, tmp_path) -> None:
    """UltraPlan worker 应继承 ZA_CONFIG_PATH，且不再禁用日志。"""
    import zero_agent.assets.ga_ultraplan as up

    captured: dict[str, object] = {}

    def run_worker(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("ZA_CONFIG_PATH", str(tmp_path / "live.yaml"))
    monkeypatch.setattr(up.subprocess, "run", run_worker)
    monkeypatch.setattr(up, "_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(up, "_TASK_SLUG", "case")

    before = time.monotonic()
    output = up._subagent("worker", llm_no=2, timeout=17)

    cmd = captured["cmd"]
    worker_args = cmd[cmd.index("zero_agent.runners.cli") + 1:]
    assert worker_args[worker_args.index("-c") + 1] == str(tmp_path / "live.yaml")
    assert "--nolog" not in cmd
    assert "--no-user-tools" in cmd
    deadline = float(captured["env"]["ZERO_AGENT_SUBAGENT_DEADLINE"])
    assert before + 17 <= deadline <= time.monotonic() + 17
    assert output.endswith(".out.txt")


def test_ultraplan_repeated_worker_preserves_prior_prompt_and_result(monkeypatch, tmp_path):
    import zero_agent.assets.ga_ultraplan as up

    def run_worker(argv, **kwargs):
        prompt = Path(argv[argv.index("--func") + 1])
        prompt.with_suffix(".out.txt").write_text(prompt.read_text())
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(up, "_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(up.subprocess, "run", run_worker)
    first = up._subagent("Verifier", "first review")
    second = up._subagent("Verifier", "follow-up review")

    assert first != second
    with open(first, encoding="utf-8") as stream:
        assert stream.read() == "first review"
    with open(second, encoding="utf-8") as stream:
        assert stream.read() == "follow-up review"


def test_cancelled_ultraplan_worker_does_not_start_next_mapchain_step(monkeypatch, tmp_path):
    import zero_agent.assets.ga_ultraplan as up

    def run_worker(argv, **kwargs):
        prompt = Path(argv[argv.index("--func") + 1])
        prompt.with_suffix(".out.txt").write_text("partial output")
        return subprocess.CompletedProcess(argv, 4, "", "")

    def next_step(_output):
        pytest.fail("mapchain advanced using a cancelled worker's partial output")

    monkeypatch.setattr(up, "_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(up, "_PLANNED", True)
    monkeypatch.setattr(up, "_tasks", [])
    monkeypatch.setattr(up, "_current", "idle")
    monkeypatch.setattr(up, "_SESSION", None)
    monkeypatch.setattr(up.subprocess, "run", run_worker)
    with pytest.raises(RuntimeError, match="subagent cancelled"):
        up.mapchain(["doc"], ("Verifier", "Review {item}"), next_step)


def test_macljqctrl_import_does_not_crash():
    """macljqctrl module imports without crashing."""
    # On macOS with Quartz available, this works normally.
    # On non-macOS platforms, the import may fail or print errors.
    try:
        import zero_agent.utils.macljqctrl  # noqa: F401
    except ImportError:
        # Allowed: platform dependency
        pass


def test_ljqctrl_bg_import_does_not_crash():
    """ljqctrl_bg module imports without crashing."""
    try:
        import zero_agent.utils.ljqctrl_bg  # noqa: F401
    except ImportError:
        pass


def test_goal_mode_continuation_has_phases():
    """Goal mode CONTINUATION_PROMPT contains 创造阶段, 检验阶段, 改进阶段."""
    from zero_agent.reflect.goal_mode import CONTINUATION_PROMPT
    assert "创造阶段" in CONTINUATION_PROMPT
    assert "检验阶段" in CONTINUATION_PROMPT
    assert "改进阶段" in CONTINUATION_PROMPT


def test_project_mode_plugin_setup():
    """project_mode setup() registers an llm request transform."""
    from zero_agent.extensions.context import ExtensionContext
    from zero_agent.extensions.runtime import ExtensionRuntime
    from zero_agent.plugins.project_mode import setup
    from zero_agent.tools.registry import ToolRegistry

    runtime = ExtensionRuntime(registry=ToolRegistry())
    setup(ExtensionContext("project_mode", runtime))
    assert len(runtime._llm_request) == 1


def test_project_mode_injects_into_request_copy(tmp_path):
    """project_mode 只改请求副本，不写回调用方消息列表."""
    from types import SimpleNamespace

    from zero_agent.extensions.context import ExtensionContext
    from zero_agent.extensions.events import LlmRequest
    from zero_agent.extensions.runtime import ExtensionRuntime
    from zero_agent.plugins.project_mode import setup
    from zero_agent.tools.registry import ToolRegistry

    workspace = tmp_path / "ws"
    projects = workspace / "projects"
    projects.mkdir(parents=True)
    (projects / f".active_project.{os.getpid()}").write_text(
        "demo", encoding="utf-8",
    )
    config = SimpleNamespace(workspace_dir=str(workspace))
    handler = SimpleNamespace(parent=SimpleNamespace(config=config))
    runtime = ExtensionRuntime(registry=ToolRegistry())
    runtime.agent = SimpleNamespace(handler=handler)
    setup(ExtensionContext("project_mode", runtime))

    request = LlmRequest(
        model="m",
        messages=[{"role": "user", "content": "hello"}],
        tools=[],
    )
    updated = runtime.run_llm_request(request)

    assert "[Project Mode] 当前项目：demo" in updated.messages[-1]["content"]
    assert request.messages[-1]["content"] == "hello"
