"""ReflectRunner integration with durable scheduled runs."""

from __future__ import annotations

from pathlib import Path

from zero_agent.core.checkpoint import save as save_checkpoint
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.reflect.scheduler_state import ScheduledRun
from zero_agent.runners.reflect_runner import ReflectRunner


class _Config:
    def __init__(self, tmp_path: Path, session_id: str = "cli-test") -> None:
        self.sessions_dir = str(tmp_path / "sessions")
        self.workspace_dir = str(tmp_path / "ws")
        self._checkpoint_session_id = session_id


class _Agent:
    def __init__(self, tmp_path: Path, restored: bool = True) -> None:
        self.config = _Config(tmp_path)
        self.restored = restored
        self.calls: list[tuple[str, dict]] = []
        self.restore_calls: list[dict] = []
        self.cleared = 0
        self.closed = 0

    def clear_pending_task(self) -> None:
        self.cleared += 1

    def restore_checkpoint(self, data: dict) -> bool:
        self.restore_calls.append(data)
        return self.restored

    def close(self) -> None:
        self.closed += 1

    def run(self, task, **kwargs):
        self.calls.append((task, kwargs))
        yield "work"
        return TerminalEvent(status=TerminalStatus.COMPLETED, reason="done")


def _run(tmp_path: Path, **fields) -> ScheduledRun:
    defaults = dict(
        kind="start",
        task_id="alpha",
        run_id="alpha-1-abc",
        checkpoint_session_id="sched-alpha-1-abc",
        report_path=str(tmp_path / "done" / "alpha.md"),
        project_id="proj",
        task_kind="report",
        expected_artifacts=(str(tmp_path / "done" / "alpha.md"),),
    )
    defaults.update(fields)
    return ScheduledRun("prompt text", **defaults)


def test_scheduled_start_passes_contract_and_scopes_checkpoint(tmp_path: Path) -> None:
    agent = _Agent(tmp_path)
    runner = ReflectRunner(agent, "/fake/path/scheduler.py")
    run = _run(tmp_path)

    terminal = runner._run_scheduled(run)

    assert terminal.status == TerminalStatus.COMPLETED
    assert agent.cleared == 1
    task, kwargs = agent.calls[0]
    assert isinstance(task, ScheduledRun)
    assert kwargs["record_activity"] is False
    assert kwargs["project_id"] == "proj"
    assert kwargs["task_kind"] == "report"
    assert kwargs["expected_artifacts"] == (str(tmp_path / "done" / "alpha.md"),)
    # The run used its own checkpoint identity and restored the caller's.
    assert agent.config._checkpoint_session_id == "cli-test"


def test_resume_restores_checkpoint_before_running(tmp_path: Path) -> None:
    agent = _Agent(tmp_path)
    payload = {
        "version": 1,
        "session_id": "sched-alpha-1-abc",
        "status": "waiting",
        "created_at": 1.0,
    }
    save_checkpoint(agent.config.sessions_dir, "sched-alpha-1-abc", payload)
    runner = ReflectRunner(agent, "/fake/path/scheduler.py")
    run = ScheduledRun(
        "批准",
        kind="resume",
        task_id="alpha",
        run_id="alpha-1-abc",
        checkpoint_session_id="sched-alpha-1-abc",
        report_path=str(tmp_path / "done" / "alpha.md"),
        project_id="proj",
        task_kind="report",
        expected_artifacts=(str(tmp_path / "done" / "alpha.md"),),
        reply_id="reply-1",
    )

    terminal = runner._run_scheduled(run)

    assert terminal.status == TerminalStatus.COMPLETED
    assert agent.restore_calls and agent.restore_calls[0]["session_id"] == "sched-alpha-1-abc"
    task, kwargs = agent.calls[0]
    assert str(task) == "批准"
    assert kwargs["expected_artifacts"] == (str(tmp_path / "done" / "alpha.md"),)
    assert agent.config._checkpoint_session_id == "cli-test"


def test_resume_without_checkpoint_fails_without_running(tmp_path: Path) -> None:
    agent = _Agent(tmp_path)
    runner = ReflectRunner(agent, "/fake/path/scheduler.py")
    run = _run(tmp_path, kind="resume", reply_id="reply-1")

    terminal = runner._run_scheduled(run)

    assert terminal.status == TerminalStatus.FAILED
    assert terminal.reason == "checkpoint_missing"
    assert agent.calls == []
    assert agent.config._checkpoint_session_id == "cli-test"


def test_scheduled_run_uses_the_factory_agent_and_closes_it(tmp_path: Path) -> None:
    primary = _Agent(tmp_path)
    isolated = _Agent(tmp_path)
    runner = ReflectRunner(
        primary,
        "/fake/path/scheduler.py",
        agent_factory=lambda: isolated,
    )

    terminal = runner._run_scheduled(_run(tmp_path))

    assert terminal.status == TerminalStatus.COMPLETED
    assert primary.calls == []
    assert primary.cleared == 0
    assert isolated.cleared == 1
    assert isolated.closed == 1
    assert isolated.calls[0][1]["expected_artifacts"] == (
        str(tmp_path / "done" / "alpha.md"),
    )
    assert primary.config._checkpoint_session_id == "cli-test"


def test_scheduled_run_never_drops_expected_artifacts_on_typeerror(tmp_path: Path) -> None:
    class NarrowAgent(_Agent):
        def __init__(self, tmp_path: Path) -> None:
            super().__init__(tmp_path)
            self.seen_artifacts: list[tuple[str, ...]] = []

        def run(self, task, record_activity=True, expected_artifacts=()):
            self.seen_artifacts.append(tuple(expected_artifacts))
            self.calls.append((task, {"record_activity": record_activity}))
            yield "work"
            return TerminalEvent(status=TerminalStatus.COMPLETED, reason="done")

    agent = NarrowAgent(tmp_path)
    runner = ReflectRunner(agent, "/fake/path/scheduler.py")

    terminal = runner._run_scheduled(_run(tmp_path))

    assert terminal.status == TerminalStatus.COMPLETED
    assert agent.seen_artifacts == [(str(tmp_path / "done" / "alpha.md"),)]
    assert agent.config._checkpoint_session_id == "cli-test"
