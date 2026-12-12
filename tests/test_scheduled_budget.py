"""Scheduled deadlines and stop() at the reflect check / on_done boundary."""

from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

from zero_agent.core.checkpoint import save as save_checkpoint
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.reflect.scheduler_state import ScheduledRun
from zero_agent.runners import reflect_runner
from zero_agent.runners.reflect_runner import ReflectRunner


@pytest.fixture
def module(tmp_path, monkeypatch):
    path = tmp_path / "budget_reflect.py"
    path.write_text(
        "ONCE = True\n"
        "def init(args):\n"
        "    global check, on_done\n"
        "    check = lambda: args['task']\n"
        "    on_done = args['done']\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, path.stem, None)
    return str(path)


def _run(runner, task):
    results = []
    runner.run_loop({"task": task, "done": results.append})
    result, = results
    assert isinstance(result, TerminalEvent)
    return result


def _task(seconds, kind="start"):
    return ScheduledRun(
        "work", task_id="report", run_id="r1", kind=kind,
        checkpoint_session_id="sched-r1", budget_seconds=seconds,
    )


class _Agent:
    def __init__(self, tmp_path):
        self.config = SimpleNamespace(
            workspace_dir=str(tmp_path), sessions_dir=str(tmp_path / "sessions"),
            _checkpoint_session_id="caller",
        )
        self.restored = False
        self.runs = 0
        self.aborted = threading.Event()
        self.closed = False

    def restore_checkpoint(self, data):
        self.restored = True
        return True

    def run(self, task, **kwargs):
        self.runs += 1
        yield "working"
        return TerminalEvent(status=TerminalStatus.COMPLETED)

    def abort(self):
        self.aborted.set()

    def close(self):
        self.closed = True


def _checkpoint(agent):
    save_checkpoint(agent.config.sessions_dir, "sched-r1", {
        "version": 1, "session_id": "sched-r1", "status": "waiting",
    })


def _assert_exhausted(result):
    assert result.status is TerminalStatus.BUDGET_EXHAUSTED
    assert result.reason == "scheduled_budget_exhausted"


@pytest.mark.parametrize("kind", ["start", "resume"])
def test_zero_remaining_budget_never_runs_or_restores(module, tmp_path, kind):
    agent = _Agent(tmp_path)
    _checkpoint(agent)
    result = _run(ReflectRunner(agent, module), _task(0.0, kind))

    _assert_exhausted(result)
    assert not agent.restored and agent.runs == 0
    assert not agent.aborted.is_set()
    assert agent.config._checkpoint_session_id == "caller"


def test_setup_can_spend_remaining_budget_before_resume(module, tmp_path, monkeypatch):
    primary, isolated = _Agent(tmp_path), _Agent(tmp_path)
    _checkpoint(isolated)
    now = 100.0
    monkeypatch.setattr(reflect_runner, "time", SimpleNamespace(monotonic=lambda: now))

    def factory():
        nonlocal now
        now += 2
        return isolated

    result = _run(ReflectRunner(primary, module, factory), _task(2.0, "resume"))

    _assert_exhausted(result)
    assert not isolated.restored and isolated.runs == 0
    assert isolated.closed and primary.config._checkpoint_session_id == "caller"


class _BlockedAgent(_Agent):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.entered = threading.Event()
        self.finished = False
        self.continued = False

    def run(self, task, **kwargs):
        self.runs += 1
        try:
            yield "before"
            self.entered.set()
            self.aborted.wait(3)  # Fail boundedly if the runner never interrupts us.
            yield "too late"
            self.continued = True
            return TerminalEvent(status=TerminalStatus.COMPLETED)
        finally:
            self.finished = True


def test_deadline_interrupts_a_blocked_generator_without_replay(module, tmp_path, capsys):
    primary, isolated = _Agent(tmp_path), _BlockedAgent(tmp_path)
    _checkpoint(isolated)
    runner = ReflectRunner(primary, module, lambda: isolated)
    result = _run(runner, _task(0.15, "resume"))

    _assert_exhausted(result)
    assert isolated.restored and isolated.runs == 1 and isolated.aborted.is_set()
    assert isolated.finished and not isolated.continued and isolated.closed
    assert capsys.readouterr().out == "before"
    assert not primary.aborted.is_set() and primary.config._checkpoint_session_id == "caller"


@pytest.mark.parametrize("seconds", [None, 60.0])
def test_stop_interrupts_only_the_executing_scheduled_agent(module, tmp_path, seconds):
    primary, isolated = _Agent(tmp_path), _BlockedAgent(tmp_path)
    runner = ReflectRunner(primary, module, lambda: isolated)
    results = []
    thread = threading.Thread(
        target=runner.run_loop, args=({"task": _task(seconds), "done": results.append},),
        daemon=True,
    )
    thread.start()
    try:
        assert isolated.entered.wait(2)
        runner.stop()
        thread.join(2)
        assert not thread.is_alive()
        result, = results
        assert result.status is TerminalStatus.CANCELLED
        assert isolated.aborted.is_set() and isolated.finished and isolated.closed
        assert isolated.runs == 1 and not isolated.continued
        assert not primary.aborted.is_set()
    finally:
        isolated.aborted.set()
        thread.join(2)


@pytest.mark.parametrize("late_chunk", [False, True])
def test_expiry_at_a_generator_boundary_does_not_depend_on_timer_dispatch(
    module, tmp_path, monkeypatch, capsys, late_chunk,
):
    now = 100.0
    monkeypatch.setattr(reflect_runner, "time", SimpleNamespace(monotonic=lambda: now))
    agent = _Agent(tmp_path)

    def run(task, **kwargs):
        nonlocal now
        now += 60
        if late_chunk:
            yield "late"
            pytest.fail("generator advanced past the deadline")
        return TerminalEvent(status=TerminalStatus.COMPLETED)

    agent.run = run
    result = _run(ReflectRunner(agent, module), _task(60.0))

    _assert_exhausted(result)
    assert capsys.readouterr().out == ""
    if not late_chunk:
        assert not agent.aborted.is_set()


def test_fast_wait_disarms_deadline_and_late_stop(module, tmp_path):
    agent = _Agent(tmp_path)
    waiting = TerminalEvent(status=TerminalStatus.WAITING, reason="approval")

    def run(task, **kwargs):
        yield "before"
        return waiting

    agent.run = run
    runner = ReflectRunner(agent, module)
    result = _run(runner, _task(0.15))
    runner.stop()

    assert result is waiting
    assert not agent.aborted.wait(0.25)


def test_wait_budget_includes_restore_and_execution_but_excludes_agent_close(module, tmp_path, monkeypatch):
    primary, isolated = _Agent(tmp_path), _Agent(tmp_path)
    _checkpoint(isolated)
    now = 100.0
    monkeypatch.setattr(reflect_runner, "time", SimpleNamespace(monotonic=lambda: now))

    def factory():
        nonlocal now
        now += 1
        return isolated

    def restore(data):
        nonlocal now
        now += 2
        return True

    def run(task, **kwargs):
        nonlocal now
        now += 3
        yield "working"
        return TerminalEvent(status=TerminalStatus.WAITING, reason="approval")

    def close():
        nonlocal now
        now += 20

    isolated.restore_checkpoint = restore
    isolated.run = run
    isolated.close = close
    task = _task(10.0, "resume")
    assert _run(ReflectRunner(primary, module, factory), task).status is TerminalStatus.WAITING
    assert task.execution_elapsed == 6


def test_scheduled_sync_type_error_does_not_replay_a_started_run(module, tmp_path):
    agent = _Agent(tmp_path)

    def run(task, **kwargs):
        agent.runs += 1
        raise TypeError("failure after starting work")

    agent.run = run
    result = _run(ReflectRunner(agent, module), _task(60.0))

    assert result.status is TerminalStatus.FAILED and result.reason == "TypeError"
    assert agent.runs == 1


def test_stop_does_not_cancel_an_ordinary_reflect_task(module, tmp_path):
    agent = _Agent(tmp_path)
    runner = ReflectRunner(agent, module)

    def run(task, **kwargs):
        runner.stop()
        yield "finishing"
        return TerminalEvent(status=TerminalStatus.COMPLETED)

    agent.run = run
    result = _run(runner, "ordinary task")

    assert result.status is TerminalStatus.COMPLETED
    assert not agent.aborted.is_set()


def test_rebuilt_code_tool_keeps_scheduled_scope_until_run_finishes(module, tmp_path, monkeypatch):
    from zero_agent.tools.builtin import code as tools
    from zero_agent.tools.registry import ToolRegistry
    from zero_agent.utils.subagent_registry import DEADLINE_ENV, PARENT_AGENT_ID_ENV, REGISTRY_ENV

    launches = []

    def code_run(**kwargs):
        launches.append(kwargs)
        yield "working"

    monkeypatch.setattr(tools, "code_run", code_run)
    monkeypatch.delenv(DEADLINE_ENV, raising=False)
    monkeypatch.delenv(REGISTRY_ENV, raising=False)
    monkeypatch.delenv(PARENT_AGENT_ID_ENV, raising=False)
    registry_path = tmp_path / "ledger" / "children" / "run.jsonl"
    task = _task(60)
    task.child_registry_path = str(registry_path)

    class Parent(_Agent):
        def call_tool(self):
            registry = ToolRegistry()
            tools.register_code_tools(registry, self.config)
            return registry.get("code_run").handler({"script": "print('work')"}, None, None)

        def run(self, task, **kwargs):
            self.config = SimpleNamespace(
                workspace_dir=str(tmp_path), resolved_tool_language="en", sandbox_mode="off",
            )
            yield from self.call_tool()
            return TerminalEvent(status=TerminalStatus.COMPLETED)

    agent = Parent(tmp_path)
    before = reflect_runner.time.monotonic()
    result = _run(ReflectRunner(agent, module), task)
    assert result.status == TerminalStatus.COMPLETED
    active = launches[0]
    deadline = float(active["env"][DEADLINE_ENV])
    assert before + 60 <= deadline <= reflect_runner.time.monotonic() + 60
    assert active["env"][REGISTRY_ENV] == str(registry_path)
    assert active["env"][PARENT_AGENT_ID_ENV] == task.run_id
    assert str(registry_path.parent) in active["sandbox_extra_roots"]
    assert str(registry_path.parent.parent) not in active["sandbox_extra_roots"]
    assert registry_path.parent.is_dir()
    list(agent.call_tool())
    assert DEADLINE_ENV not in launches[1]["env"]
    assert REGISTRY_ENV not in launches[1]["env"]
    assert str(registry_path.parent) not in launches[1]["sandbox_extra_roots"]
