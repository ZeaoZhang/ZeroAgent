"""Local manager -> task CLI -> code_run, without an LLM or a live desktop."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from zero_agent.reflect.subagent import SubAgentManager
from zero_agent.utils.subagent_registry import (
    EXIT_AFTER_ROUND_ENV,
    PARENT_AGENT_ID_ENV,
    REGISTRY_ENV,
    SESSION_ID_ENV,
    append_subagent_event,
    read_subagent_events,
)


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    path = str(tmp_path / "session.jsonl")
    monkeypatch.setenv(REGISTRY_ENV, path)
    monkeypatch.setenv(SESSION_ID_ENV, "session-1")
    monkeypatch.setenv(PARENT_AGENT_ID_ENV, "turn-1")
    monkeypatch.delenv("ZERO_AGENT_SUBAGENT_DEADLINE", raising=False)
    monkeypatch.delenv("ZERO_AGENT_MANAGED_SUBAGENT_ID", raising=False)
    monkeypatch.delenv("ZERO_AGENT_SUBAGENT_GROUP", raising=False)
    monkeypatch.delenv("ZERO_AGENT_WORKER_OWNERS", raising=False)
    return path


def _worker(monkeypatch, script, on_start=None, *, pass_fds=()):
    """Substitute a local Python worker for the installed CLI binary only."""
    spawn = subprocess.Popen

    def start(cmd, **kwargs):
        args = cmd[cmd.index("--task"):]
        proc = spawn([sys.executable, "-c", script, *args], pass_fds=pass_fds, **kwargs)
        if on_start:
            on_start(proc, kwargs["env"])
        return proc

    monkeypatch.setattr(subprocess, "Popen", start)


_TASK_CLI = """
import sys
from types import SimpleNamespace
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.runners.cli import _run_task_mode
from zero_agent.tools.builtin.code import register_code_tools
from zero_agent.tools.registry import ToolRegistry

class Agent:
    config = SimpleNamespace(workspace_dir=sys.argv[2], resolved_tool_language='en', sandbox_mode='off')

    def run(self, prompt, **kwargs):
        if prompt == 'completed':
            tools = ToolRegistry()
            register_code_tools(tools, self.config)
            script = '''import json, os
print(json.dumps({key: os.environ.get(key) for key in (
    'ZERO_AGENT_DESKTOP_SESSION_ID', 'ZERO_AGENT_PARENT_AGENT_ID',
    'ZERO_AGENT_SUBAGENT_REGISTRY', 'ZERO_AGENT_SUBAGENT_DEADLINE',
    'ZERO_AGENT_MANAGED_SUBAGENT_ID', 'ZERO_AGENT_TASK_EXIT_AFTER_ROUND',
    'ZA_RESUME_CHECKPOINT',
)}))'''
            result = drain(tools.get('code_run').handler({'script': script}, None, None))
            yield result['stdout']
        else:
            yield 'partial output'
        return TerminalEvent(status=TerminalStatus(prompt), reason='test')

def drain(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value

_run_task_mode(Agent(), sys.argv[2])
"""


def test_one_registry_identity_across_manager_task_cli_and_nested_tool(monkeypatch, tmp_path, desktop):
    _worker(monkeypatch, _TASK_CLI)
    monkeypatch.setenv("ZA_RESUME_CHECKPOINT", "parent-only")
    manager = SubAgentManager(1, str(tmp_path), budget_seconds=15)
    task = manager.submit("research", "completed")
    result = manager.run_all()["research"]
    assert result["status"] == "done", result["error"]
    assert result["result"].endswith("[ROUND END]\n")
    nested = json.loads(result["result"].split("[ROUND END]")[0])
    events, _ = read_subagent_events(desktop)
    assert [e["status"] for e in events] == ["running", "completed"]
    for event in events:
        assert event["type"] == "subagent"
        assert event["id"] == task.agent_id == nested[PARENT_AGENT_ID_ENV]
        assert event["parent_id"] == "turn-1"
        assert event["session_id"] == nested[SESSION_ID_ENV] == "session-1"
        assert event["task_id"] == "research"
        assert event["pid"] == task.process.pid
        assert event["task_dir"] == task.io_dir
        assert event["output_path"] == str(Path(task.io_dir) / "output.txt")
    assert events[-1]["updated_at"] >= events[0]["created_at"]
    assert nested[REGISTRY_ENV] == desktop
    assert float(nested["ZERO_AGENT_SUBAGENT_DEADLINE"]) > time.monotonic()
    assert nested["ZERO_AGENT_MANAGED_SUBAGENT_ID"] is None
    assert nested[EXIT_AFTER_ROUND_ENV] is None
    assert nested["ZA_RESUME_CHECKPOINT"] is None
    assert os.environ[PARENT_AGENT_ID_ENV] == "turn-1"
    assert os.environ["ZA_RESUME_CHECKPOINT"] == "parent-only"


@pytest.mark.parametrize("terminal, expected", [
    ("waiting", "failed"), ("cancelled", "cancelled"), ("budget_exhausted", "budget_exhausted"),
])
def test_managed_single_round_never_reports_partial_delivery_as_success(
    monkeypatch, tmp_path, desktop, terminal, expected,
):
    _worker(monkeypatch, _TASK_CLI)
    manager = SubAgentManager(base_dir=str(tmp_path))
    manager.submit("task", terminal)
    outcome = manager.run_all()["task"]
    assert outcome["status"] == expected
    assert terminal in outcome["error"]
    events, _ = read_subagent_events(desktop)
    assert [event["status"] for event in events] == ["running", expected]


def test_cancel_owns_only_local_branch_even_with_foreign_registry_pid(monkeypatch, tmp_path, desktop):
    launched = threading.Event()
    workers = []

    def on_start(proc, env):
        workers.append(proc)
        if len(workers) == 2:
            launched.set()

    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"]) as foreign:
        try:
            _worker(monkeypatch, """
import sys, time
from pathlib import Path
root = Path(sys.argv[2])
if root.name != 'sibling':
    time.sleep(10)
(root / 'output.md').write_text('ok')
""", on_start)
            manager = SubAgentManager(2, str(tmp_path), budget_seconds=5)
            root = manager.submit("root", "prompt")
            child = manager.submit("child", "prompt", parent_task_id="root")
            leaf = manager.submit("leaf", "prompt", parent_task_id="child")
            sibling = manager.submit("sibling", "prompt")
            assert append_subagent_event(desktop, {
                "id": "foreign", "type": "subagent", "status": "running", "parent_id": child.agent_id,
                "session_id": "session-1", "pid": foreign.pid,
            })
            with ThreadPoolExecutor(max_workers=1) as executor:
                run = executor.submit(manager.run_all)
                assert launched.wait(3)
                assert not manager.cancel("foreign")
                assert manager.cancel("root")
                assert not manager.cancel("root")
                outcomes = run.result(timeout=5)
            assert foreign.poll() is None
            assert child.parent_id == root.agent_id and leaf.parent_id == child.agent_id
            assert sibling.parent_id == "turn-1"
            assert [outcomes[k]["status"] for k in ("root", "child", "leaf")] == ["cancelled"] * 3
            assert all(t.process.returncode is not None for t in (root, child))
            assert leaf.process is None
            assert outcomes["sibling"] == {"status": "done", "result": "ok", "error": ""}
            events, _ = read_subagent_events(desktop)
            assert {e["id"] for e in events if e["status"] == "cancelled"} == {
                root.agent_id, child.agent_id, leaf.agent_id,
            }
        finally:
            foreign.kill()


def test_budget_stops_all_workers_and_does_not_restart_for_queued_or_later_work(
    monkeypatch, tmp_path, desktop,
):
    deadlines = []
    _worker(monkeypatch, """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(10)
""", lambda proc, env: deadlines.append(env["ZERO_AGENT_SUBAGENT_DEADLINE"]))
    manager = SubAgentManager(2, str(tmp_path), budget_seconds=0.5)
    a, b, queued = [manager.submit(key, "prompt") for key in ("a", "b", "queued")]
    outcomes = manager.run_all()
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    assert {r["status"] for r in outcomes.values()} == {"budget_exhausted"}
    assert a.process.returncode is not None and b.process.returncode is not None
    assert queued.process is None
    later = manager.submit("later", "prompt")
    assert manager.run_all()["later"]["status"] == "budget_exhausted"
    assert later.process is None
    events, _ = read_subagent_events(desktop)
    assert {e["task_id"] for e in events if e["status"] == "budget_exhausted"} == set(outcomes) | {"later"}


def test_inherited_deadline_cannot_be_extended(monkeypatch, tmp_path, desktop):
    monkeypatch.setenv("ZERO_AGENT_SUBAGENT_DEADLINE", str(time.monotonic() - 1))
    manager = SubAgentManager(base_dir=str(tmp_path), budget_seconds=60)
    task = manager.submit("too-late", "prompt")
    assert manager.run_all()["too-late"]["status"] == "budget_exhausted"
    assert task.process is None and not Path(task.io_dir).exists()


@pytest.mark.parametrize("limit", [-1, float("inf"), float("nan")])
def test_invalid_budget_cannot_disable_enforcement(limit):
    with pytest.raises(ValueError):
        SubAgentManager(budget_seconds=limit)


def test_failed_launch_and_old_outputs_do_not_poison_siblings_or_cleanup(monkeypatch, tmp_path, desktop):
    old = tmp_path / "existing"
    old.mkdir()
    (old / "output.txt").write_text("someone else's work")
    manager = SubAgentManager(base_dir=str(tmp_path))
    with pytest.raises(ValueError):
        manager.submit("../escape", "prompt")
    manager.submit("broken", "prompt")
    with pytest.raises(ValueError):
        manager.submit("broken", "duplicate")
    task = manager.submit("existing", "no output")
    spawn = subprocess.Popen

    def launch(cmd, **kwargs):
        if Path(cmd[cmd.index("--task") + 1]).name == "broken":
            raise OSError("cannot spawn worker")
        return spawn([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    outcomes = manager.run_all()
    assert outcomes["broken"]["status"] == "failed"
    assert "cannot spawn worker" in outcomes["broken"]["error"]
    assert outcomes["existing"]["status"] == "failed"
    assert "output.txt" in outcomes["existing"]["error"]
    events, _ = read_subagent_events(desktop)
    assert {e["task_id"] for e in events if e["status"] == "failed"} == {"broken", "existing"}
    manager.cleanup()
    assert not Path(task.io_dir).exists()
    assert (old / "output.txt").read_text() == "someone else's work"


def test_cleanup_cancels_before_removing_owned_directories(monkeypatch, tmp_path, desktop):
    launched = threading.Event()
    _worker(monkeypatch, "import time; time.sleep(10)", lambda *_: launched.set())
    manager = SubAgentManager(1, str(tmp_path), budget_seconds=5)
    first = manager.submit("first", "prompt")
    second = manager.submit("second", "prompt")
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = executor.submit(manager.run_all)
        assert launched.wait(3)
        manager.cleanup()
        assert first.process.returncode is not None
        assert not Path(first.io_dir).exists() and second.process is None
        assert {r["status"] for r in run.result(timeout=3).values()} == {"cancelled"}
    manager.cleanup()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_cancel_terminates_the_owned_worker_group(monkeypatch, tmp_path, desktop):
    # EOF after cancellation proves even a TERM-resistant grandchild exited.
    import socket

    reader, writer = socket.socketpair()
    with reader, writer:
        reader.settimeout(3)
        fd = writer.fileno()
        _worker(monkeypatch, f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', '''
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write({fd}, b'!')
time.sleep(8)
'''], pass_fds=({fd},))
time.sleep(8)
""", pass_fds=(fd,))
        manager = SubAgentManager(base_dir=str(tmp_path), budget_seconds=5)
        manager.submit("root", "prompt")
        with ThreadPoolExecutor(max_workers=1) as executor:
            run = executor.submit(manager.run_all)
            assert reader.recv(1) == b"!"
            writer.close()
            manager.cancel_all()
            assert reader.recv(1) == b""
            assert run.result(timeout=3)["root"]["status"] == "cancelled"


@pytest.mark.parametrize("expired", ["scheduled", "inherited"])
def test_code_run_manager_cannot_outlive_either_owner(
    monkeypatch, tmp_path, mock_config, expired,
):
    from zero_agent.tools.builtin.code import register_code_tools
    from zero_agent.tools.registry import ToolRegistry

    now = time.monotonic()
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("ZERO_AGENT_SUBAGENT_DEADLINE", str(now - 1 if expired == "inherited" else now + 30))
    mock_config._scheduled_deadline = now - 1 if expired == "scheduled" else now + 30
    mock_config.workspace_dir = str(tmp_path)
    mock_config.sandbox_mode = "off"
    tools = ToolRegistry()
    register_code_tools(tools, mock_config)
    script = """
import os, time
from pathlib import Path
from zero_agent.reflect.subagent import SubAgentManager

manager = SubAgentManager(budget_seconds=1)
task = manager.submit('late', 'never run')
assert float(os.environ['ZERO_AGENT_SUBAGENT_DEADLINE']) < time.monotonic()
result = manager.run_all()
assert task.process is None
Path('outcome').write_text(result['late']['status'])
"""
    chunks = list(tools.get("code_run").handler({"script": script}, None, None))
    assert (tmp_path / "outcome").is_file(), chunks
    assert (tmp_path / "outcome").read_text() == "budget_exhausted"


@pytest.mark.skipif(os.name != "posix", reason="desktop POSIX cancellation")
def test_desktop_termination_of_parent_cancels_queued_descendants_only(monkeypatch, tmp_path, desktop):
    _worker(monkeypatch, """
from pathlib import Path
import signal, sys
directory = Path(sys.argv[2])
if directory.name == 'root':
    signal.raise_signal(signal.SIGTERM)
(directory / 'output.txt').write_text('ok')
""")
    manager = SubAgentManager(1, str(tmp_path))
    manager.submit("root", "prompt")
    child = manager.submit("child", "prompt", parent_task_id="root")
    manager.submit("independent", "prompt")
    outcomes = manager.run_all()
    assert outcomes["root"]["status"] == outcomes["child"]["status"] == "cancelled"
    assert child.process is None
    assert outcomes["independent"]["status"] == "done"


def test_registry_cancel_requests_reach_only_the_live_owner(monkeypatch, tmp_path, desktop):
    from zero_agent.utils.subagent_registry import request_subagent_cancel

    launched = threading.Event()

    def started(_proc, env):
        if env["ZERO_AGENT_MANAGED_SUBAGENT_ID"] == root.agent_id:
            launched.set()

    _worker(monkeypatch, """
from pathlib import Path
import sys, time
directory = Path(sys.argv[2])
if directory.name == 'root':
    time.sleep(10)
(directory / 'output.txt').write_text('ok')
""", started)
    manager = SubAgentManager(1, str(tmp_path), budget_seconds=5)
    root = manager.submit("root", "work")
    child = manager.submit("child", "work", parent_task_id="root")
    manager.submit("sibling", "work")
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = executor.submit(manager.run_all)
        assert launched.wait(3)
        assert request_subagent_cancel(desktop, root.agent_id)
        outcomes = run.result(timeout=3)
    assert outcomes["root"]["status"] == outcomes["child"]["status"] == "cancelled"
    assert child.process is None
    assert outcomes["sibling"]["status"] == "done"


def test_worker_import_ignores_the_package_in_its_workspace(tmp_path):
    from zero_agent.utils.upgrade import pinned_module_argv

    shadow = tmp_path / "zero_agent"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise RuntimeError('workspace package was imported')\n")

    outcome = subprocess.run(
        pinned_module_argv("zero_agent.runners.cli", "--help"),
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True, text=True, timeout=5,
    )
    assert outcome.returncode == 0, outcome.stderr
    assert "--nobg" in outcome.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group containment")
def test_stopping_code_run_reaps_its_script_and_contained_worker(tmp_path, monkeypatch):
    import socket
    from zero_agent.tools.builtin.code import code_run

    monkeypatch.delenv("ZERO_AGENT_SUBAGENT_GROUP", raising=False)
    spawn = subprocess.Popen
    stop = [False]
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.settimeout(3)
        fd = writer.fileno()

        def launch(argv, **kwargs):
            return spawn(argv, pass_fds=(fd,), **kwargs)

        monkeypatch.setattr(subprocess, "Popen", launch)
        script = f"""
import subprocess, sys
worker = "import os, time; os.write({fd}, b'!'); time.sleep(5)"
proc = subprocess.Popen([sys.executable, '-c', worker], pass_fds=({fd},))
proc.wait()
"""
        with ThreadPoolExecutor(max_workers=1) as executor:
            run = executor.submit(
                list, code_run(script, timeout=6, cwd=str(tmp_path), stop_signal=stop),
            )
            assert reader.recv(1) == b"!"
            writer.close()
            stop[0] = True
            assert reader.recv(1) == b""
            assert "[Stopped]" in "".join(run.result(timeout=3))


_BACKGROUND_CLI = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace

from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.runners import cli
from zero_agent.utils import upgrade
from zero_agent.utils.subagent_registry import DEADLINE_ENV, MANAGED_AGENT_ID_ENV

def launch_cli(module, *args):
    return [sys.executable, __file__, *args]

upgrade.pinned_module_argv = cli.pinned_module_argv = launch_cli
args = cli._build_parser().parse_args()

class Agent:
    config = SimpleNamespace()

    def run(self, prompt, **kwargs):
        if args.func:
            from zero_agent.tools.builtin.code import code_run

            lock = os.environ["ZA_TEST_NESTED_LOCK"]
            nested = (
                "import fcntl, signal, time\\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
                f"with open({lock!r}, 'wb') as lease:\\n"
                "    fcntl.flock(lease, fcntl.LOCK_EX)\\n"
                "    lease.write(b'ready')\\n"
                "    lease.flush()\\n"
                "    time.sleep(15)\\n"
            )
            yield from code_run(nested, timeout=15)
            return TerminalEvent(status=TerminalStatus.COMPLETED)
        path = Path(args.task)
        (path / "entered").touch()
        if prompt == "blocked":
            time.sleep(20)
        yield "working"
        return TerminalEvent(status=TerminalStatus.COMPLETED)

    def abort(self):
        pass

if os.environ.get(MANAGED_AGENT_ID_ENV):
    if args.func:
        cli._run_func_mode(Agent(), args.func)
    else:
        cli._run_task_mode(Agent(), args.task)
else:
    if os.environ.get(cli._SUPERVISOR_ENV) and os.environ.get("ZA_TEST_WAIT_DEADLINE"):
        os.environ[DEADLINE_ENV] = str(time.monotonic() + 2.5)
    cli.main()
"""


def _until(condition, seconds=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.025)
    pytest.fail("Timed out waiting for worker state")


@pytest.mark.parametrize(
    "stop", ["scheduled_stop", "desktop_cancel", "deadline_during_reply_wait"],
)
def test_background_cli_remains_owned_after_code_run_returns(monkeypatch, tmp_path, desktop, stop):
    from zero_agent.tools.builtin.code import code_run
    from zero_agent.utils.subagent_registry import WorkerLifetime, request_subagent_cancel

    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    if stop == "deadline_during_reply_wait":
        monkeypatch.setenv("ZA_TEST_WAIT_DEADLINE", "1")
    launcher = tmp_path / "launch.py"
    launcher.write_text(_BACKGROUND_CLI, encoding="utf-8")
    task = tmp_path / "task"
    task.mkdir()
    prompt = "wait" if stop == "deadline_during_reply_wait" else "blocked"
    (task / "input.txt").write_text(prompt, encoding="utf-8")
    owner = WorkerLifetime()
    env = os.environ.copy()
    owner.extend(env)
    command = [sys.executable, str(launcher), "--task", str(task)]
    script = f"import subprocess; subprocess.run({command!r}, check=True)"

    def event(status):
        events, _ = read_subagent_events(desktop)
        return next((entry for entry in events if entry["status"] == status), None)

    try:
        chunks = list(code_run(script, timeout=4, cwd=str(tmp_path), env=env))
        running = _until(lambda: event("running"))
        assert f"PID: {running['pid']}" in "".join(chunks)
        _until((task / "entered").exists)
        if stop == "scheduled_stop":
            owner.close()
            terminal = _until(lambda: event("cancelled"))
            assert terminal["reason"].startswith("owner_stopped")
        elif stop == "desktop_cancel":
            assert request_subagent_cancel(desktop, running["id"])
            terminal = _until(lambda: event("cancelled"))
            assert terminal["reason"].startswith("user_cancelled")
        else:
            _until(lambda: event("waiting"))
            terminal = _until(lambda: event("budget_exhausted"))
            assert terminal["reason"].startswith("subagent_deadline")
        assert terminal["terminal"] is True
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX branch process group")
def test_ultraplan_branch_timeout_kills_nested_code_run(tmp_path, monkeypatch, desktop):
    import fcntl
    from importlib import import_module

    up = import_module("zero_agent.assets." + "ga" + "_ultraplan")

    launcher = tmp_path / "worker.py"
    launcher.write_text(_BACKGROUND_CLI, encoding="utf-8")
    lock = tmp_path / "nested.lock"
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("ZERO_AGENT_SUBAGENT_GROUP", "1")
    monkeypatch.setenv("ZA_TEST_NESTED_LOCK", str(lock))
    monkeypatch.setattr(up, "_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(up, "pinned_module_argv", lambda _module: [sys.executable, str(launcher)])

    with pytest.raises(TimeoutError, match="subagent timed out"):
        up._subagent("Verifier", "review", timeout=3.5)

    with lock.open("rb") as lease:
        assert lease.read() == b"ready"
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
