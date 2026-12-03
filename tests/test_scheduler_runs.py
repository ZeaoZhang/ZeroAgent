"""Durable scheduled-run identity, waiting replies and restart recovery."""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.reflect import scheduler_state


ZA_ROOT = Path(__file__).resolve().parents[1]
START_TS = datetime(2099, 1, 2, 9, 30).timestamp()


def _load_scheduler(monkeypatch, tmp_path, name: str = ""):
    tasks = tmp_path / "sche_tasks"
    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", str(tasks))
    monkeypatch.setenv("ZA_SCHED_LOCK_PORT", "0")
    path = ZA_ROOT / "zero_agent" / "reflect" / "scheduler.py"
    module_name = f"za_scheduler_runs_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        "zero_agent.memory.compress_session.batch_process",
        lambda *args, **kwargs: {"processed": 0},
    )
    return module, tasks


def _clock(monkeypatch, module, start_ts: float = START_TS) -> dict:
    holder = {"ts": float(start_ts)}

    class ClockedDateTime(datetime):
        @classmethod
        def now(cls):
            return datetime.fromtimestamp(holder["ts"])

    monkeypatch.setattr(module, "datetime", ClockedDateTime)
    monkeypatch.setattr(module._time, "time", lambda: holder["ts"])
    module._l4_t = holder["ts"]
    return holder


def _write_task(tasks: Path, name: str, data: dict) -> None:
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8",
    )


def _state(tasks: Path) -> dict:
    return json.loads((tasks / ".state.json").read_text(encoding="utf-8"))


def _entry(tasks: Path, tid: str) -> dict:
    return _state(tasks)["tasks"][tid]


def _waiting_result(question: str = "允许执行吗？") -> TerminalEvent:
    return TerminalEvent(
        status=TerminalStatus.WAITING,
        reason="human_intervention",
        data={
            "status": "INTERRUPT",
            "data": {"question": question, "candidates": ["批准", "拒绝"]},
            "approval": {"fingerprint": "fp-1", "tool_name": "danger"},
        },
    )


def test_waiting_run_blocks_retries_and_duplicate_replies(monkeypatch, tmp_path) -> None:
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    holder = _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {
        "enabled": True,
        "repeat": "daily",
        "schedule": "09:00",
        "prompt": "需要审批的任务",
        "project_id": "proj-1",
        "task_kind": "report",
    })

    first = scheduler.check()
    assert first is not None
    assert first.kind == "start"
    assert first.task_id == "alpha"
    assert first.project_id == "proj-1"
    assert first.task_kind == "report"
    assert first.expected_artifacts == (str(tasks / "done" / "2099-01-02_0930_alpha.md"),)
    run_id = first.run_id
    checkpoint_id = first.checkpoint_session_id

    scheduler.on_done(_waiting_result())
    entry = _entry(tasks, "alpha")
    assert entry["last_status"] == "waiting"
    assert entry["waiting"]["kind"] == "approval"
    assert entry["attempts"] == 1
    wait_id = entry["wait_id"]
    assert wait_id == f"{run_id}-w1"

    # A blocked run must not be retried by the schedule clock.
    for _ in range(3):
        holder["ts"] += 600
        assert scheduler.check() is None
    assert _entry(tasks, "alpha")["attempts"] == 1

    stale_ok, stale_message = scheduler_state.submit_reply(
        "alpha", "批准", tasks, run_id="other-run",
    )
    assert not stale_ok and "Stale reply" in stale_message
    stale_wait_ok, stale_wait_message = scheduler_state.submit_reply(
        "alpha", "批准", tasks, wait_id="other-wait",
    )
    assert not stale_wait_ok and "Stale reply" in stale_wait_message

    ok, message = scheduler_state.submit_reply("alpha", "批准", tasks, run_id=run_id)
    assert ok, message
    duplicate_ok, duplicate_message = scheduler_state.submit_reply(
        "alpha", "批准", tasks, run_id=run_id,
    )
    assert not duplicate_ok
    assert "already queued" in duplicate_message

    resumed = scheduler.check()
    assert resumed is not None
    assert resumed.kind == "resume"
    assert resumed.task_id == "alpha"
    assert resumed.run_id == run_id
    assert resumed.checkpoint_session_id == checkpoint_id
    assert resumed.wait_id == wait_id
    assert str(resumed) == "批准"

    # The reply is consumed before execution; a crash cannot replay it.
    assert not (tasks / "replies" / "alpha.json").exists()
    assert scheduler.check() is None

    scheduler.on_done(TerminalEvent(status=TerminalStatus.COMPLETED, reason="done"))
    entry = _entry(tasks, "alpha")
    assert entry["last_status"] == "success"
    assert entry["consumed_replies"] == [scheduler_state._reply_identity(
        {"run_id": run_id, "wait_id": wait_id, "waiting_epoch": 1},
        "alpha",
        "批准",
    )]

    later_ok, later_message = scheduler_state.submit_reply("alpha", "批准", tasks)
    assert not later_ok
    assert "not waiting" in later_message


def test_unrelated_run_gets_its_own_checkpoint_while_a_waits(monkeypatch, tmp_path) -> None:
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {
        "enabled": True, "repeat": "daily", "schedule": "09:00", "prompt": "A",
    })
    _write_task(tasks, "beta", {
        "enabled": True, "repeat": "daily", "schedule": "09:00", "prompt": "B",
    })

    first = scheduler.check()
    assert first is not None and first.task_id == "alpha"
    scheduler.on_done(_waiting_result("A 需要审批"))

    second = scheduler.check()
    assert second is not None and second.task_id == "beta"
    assert second.run_id != first.run_id
    assert second.checkpoint_session_id != first.checkpoint_session_id
    scheduler.on_done(TerminalEvent(status=TerminalStatus.COMPLETED, reason="done"))

    # A stayed blocked; B completed.
    assert _entry(tasks, "alpha")["last_status"] == "waiting"
    assert _entry(tasks, "beta")["last_status"] == "success"

    # A restart is a new module instance token. A waiting run survives it and
    # resumes only after its own reply.
    restarted, _ = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, restarted)
    assert restarted.check() is None
    assert _entry(tasks, "alpha")["last_status"] == "waiting"

    assert scheduler_state.submit_reply("alpha", "批准", tasks)[0]
    resumed = restarted.check()
    assert resumed is not None
    assert resumed.kind == "resume"
    assert resumed.task_id == "alpha"
    assert resumed.run_id == first.run_id
    assert str(resumed) == "批准"


def test_restart_recovers_crashed_running_entry_with_error_and_attempts(
    monkeypatch, tmp_path,
) -> None:
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    holder = _clock(monkeypatch, scheduler)
    _write_task(tasks, "crashy", {
        "enabled": True, "repeat": "daily", "schedule": "09:00", "prompt": "会崩溃",
    })
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / ".state.json").write_text(json.dumps({
        "tasks": {
            "crashy": {
                "last_started_at": START_TS - 60,
                "last_finished_at": 0.0,
                "last_status": "running",
                "attempts": 2,
                "next_retry_at": 0.0,
                "run_id": "old-run",
                "checkpoint_session_id": "sched-old-run",
                "owner_pid": 1,
                "owner_token": "other-process",
            },
        },
    }), encoding="utf-8")

    # New module instance ⇒ restart; the old run is a crash, not a live run.
    restarted, _ = _load_scheduler(monkeypatch, tmp_path)
    holder = _clock(monkeypatch, restarted)
    assert restarted.check() is None
    entry = _entry(tasks, "crashy")
    assert entry["last_status"] == "failed"
    assert "restarted" in entry["last_error"]
    assert entry["attempts"] == 2
    assert entry["next_retry_at"] == START_TS + 20 * 60

    holder["ts"] += 21 * 60
    retried = restarted.check()
    assert retried is not None
    assert retried.kind == "start"
    assert retried.run_id != "old-run"
    assert retried.checkpoint_session_id != "sched-old-run"
    assert _entry(tasks, "crashy")["attempts"] == 3


def test_same_run_second_question_rejects_the_old_wait_id(monkeypatch, tmp_path) -> None:
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {
        "enabled": True, "repeat": "daily", "schedule": "09:00", "prompt": "A",
    })

    first = scheduler.check()
    assert first is not None
    scheduler.on_done(_waiting_result("第一个问题"))
    run_id = _entry(tasks, "alpha")["run_id"]
    first_wait = _entry(tasks, "alpha")["wait_id"]

    assert scheduler_state.submit_reply(
        "alpha", "回答一", tasks, run_id=run_id, wait_id=first_wait,
    )[0]
    assert scheduler.check() is not None
    scheduler.on_done(_waiting_result("第二个问题"))

    entry = _entry(tasks, "alpha")
    assert entry["run_id"] == run_id
    assert entry["wait_id"] == f"{run_id}-w2"
    second_wait = entry["wait_id"]

    # A stale panel still carrying question #1 must not resume question #2.
    stale_ok, stale_message = scheduler_state.submit_reply(
        "alpha", "回答二", tasks, run_id=run_id, wait_id=first_wait,
    )
    assert not stale_ok
    assert "Stale reply" in stale_message
    assert not (tasks / "replies" / "alpha.json").exists()

    # The same answer text is a new, valid reply for the new question.
    assert scheduler_state.submit_reply(
        "alpha", "回答一", tasks, run_id=run_id, wait_id=second_wait,
    )[0]
    resumed = scheduler.check()
    assert resumed is not None and str(resumed) == "回答一"


def test_missing_enabled_stays_disabled_everywhere(monkeypatch, tmp_path) -> None:
    from zero_agent.frontends.commands import scheduler_cmd

    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", str(tasks))
    _write_task(tasks, "legacy", {
        "repeat": "daily", "schedule": "09:00", "prompt": "历史任务",
    })

    assert scheduler.check() is None
    listing = scheduler_cmd.list_scheduler_tasks()
    assert listing[0]["name"] == "legacy"
    assert listing[0]["enabled"] is False


def test_scheduler_cmd_reply_and_status_use_the_same_state(
    monkeypatch, tmp_path,
) -> None:
    from zero_agent.frontends.commands import scheduler_cmd

    tasks = tmp_path / "sche_tasks"
    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", str(tasks))
    _write_task(tasks, "alpha", {
        "enabled": True, "repeat": "daily", "schedule": "09:00", "prompt": "A",
    })
    scheduler_state.save_state({
        "tasks": {
            "alpha": {
                "last_status": "waiting",
                "run_id": "run-1",
                "wait_id": "run-1-w1",
                "waiting_epoch": 1,
                "waiting": {
                    "kind": "approval",
                    "question": "允许执行吗？",
                    "candidates": ["批准", "拒绝"],
                    "since": START_TS,
                },
            },
        },
    }, tasks)

    listing = scheduler_cmd.list_scheduler_tasks()
    assert listing[0]["name"] == "alpha"
    assert listing[0]["status"] == "waiting"
    assert scheduler_cmd.list_waiting_tasks()[0]["kind"] == "approval"

    assert "✗" in scheduler_cmd.handle("reply run-1-w0 批准", None)
    message = scheduler_cmd.handle("reply run-1-w1 批准", None)
    assert "✓" in message
    assert (tasks / "replies" / "alpha.json").is_file()
    assert "待" not in message  # queued, not approved

    duplicate = scheduler_cmd.handle("reply run-1 批准", None)
    assert "✗" in duplicate
    assert "already queued" in duplicate
