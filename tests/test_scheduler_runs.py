"""Durable scheduled-run identity, waiting replies and restart recovery."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event, get_ident
from types import SimpleNamespace

import pytest

from zero_agent.core.types import CompletionCertificate, TerminalEvent, TerminalStatus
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
    holder = {"ts": float(start_ts), "monotonic": 0.0}

    class ClockedDateTime(datetime):
        @classmethod
        def now(cls):
            return datetime.fromtimestamp(holder["ts"])

    monkeypatch.setattr(module, "datetime", ClockedDateTime)
    monkeypatch.setattr(module, "_time", SimpleNamespace(
        time=lambda: holder["ts"], monotonic=lambda: holder["monotonic"],
    ))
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
    assert not scheduler_state.list_waiting(tasks)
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
    assert Path(second.child_registry_path).parent != Path(first.child_registry_path).parent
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


@pytest.mark.parametrize("kind", ["start", "resume"])
@pytest.mark.skipif(os.name == "nt", reason="Windows uses write-through rename")
def test_unconfirmed_run_claim_recovers_without_losing_a_queued_reply(monkeypatch, tmp_path, kind):
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {"enabled": True, "repeat": "once", "schedule": "09:00"})
    if kind == "resume":
        started = scheduler.check()
        scheduler.on_done(_waiting_result())
        assert scheduler_state.submit_reply("alpha", "answer", tasks)[0]

    def fail_sync(path):
        assert path == tasks
        raise OSError("directory sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(scheduler_state, "_sync_directory", fail_sync)
        with pytest.raises(OSError, match="directory sync failed"):
            scheduler.check()
        claimed = _entry(tasks, "alpha")
        assert claimed["last_status"] == "running"
        with pytest.raises(OSError, match="directory sync failed"):
            scheduler.check()

    run = scheduler.check()
    assert run.kind == kind
    assert run.run_id == claimed["run_id"]
    if kind == "resume":
        assert run.run_id == started.run_id and str(run) == "answer"
        assert scheduler_state.read_reply("alpha", tasks, entry=claimed) is None
    scheduler.on_done(TerminalEvent(status=TerminalStatus.COMPLETED))
    assert scheduler_state.list_runs(tasks)[0]["status"] == "success"
    assert scheduler.check() is None


@pytest.mark.parametrize("attempt_limit, status", [(2, "failed"), (1, "gave_up")])
def test_legacy_task_only_restart_failure_appears_in_inbox(monkeypatch, tmp_path, attempt_limit, status):
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {
        "enabled": True, "repeat": "once", "schedule": "09:00", "max_retries": attempt_limit,
    })
    (tasks / "state.json").write_text(json.dumps({"tasks": {"alpha": {
        "last_status": "running", "attempts": 1, "last_started_at": START_TS - 60,
        "owner_token": "previous-process",
    }}}))

    assert scheduler.check() is None
    assert not scheduler_state.list_runs(tasks)
    (row,) = scheduler_state.list_runs(tasks, include_unresolved=True, task_id="alpha", limit=0)
    assert (row["name"], row["status"], row["is_current"]) == ("alpha", status, True)
    assert row["started_at"] == START_TS - 60
    assert "runs" not in _state(tasks)
    assert not scheduler_state.list_runs(tasks, include_unresolved=True, task_id="beta")


@pytest.mark.parametrize("ledger_name", [".state.json", "state.json"])
@pytest.mark.parametrize("broken_entry", [None, 1, "invalid"])
def test_inbox_reports_malformed_task_state(monkeypatch, tmp_path, ledger_name, broken_entry):
    from zero_agent.frontends.commands import workbench

    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", str(tmp_path))
    monkeypatch.setattr(workbench, "inspect_installation", lambda: (None, []))
    (tmp_path / ledger_name).write_text(json.dumps({"tasks": {"broken": broken_entry}}))
    inbox = workbench.snapshot()
    assert {item["name"] for item in inbox["diagnostics"] if item["status"] == "error"} == {
        "runs", "waiting",
    }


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
    assert not scheduler_state.list_waiting(tasks)[0]["pending_reply"]

    # The same answer text is a new, valid reply for the new question.
    assert scheduler_state.submit_reply(
        "alpha", "回答一", tasks, run_id=run_id, wait_id=second_wait,
    )[0]
    resumed = scheduler.check()
    assert resumed is not None and str(resumed) == "回答一"


def test_competing_replies_keep_one_complete_answer_across_restart(monkeypatch, tmp_path):
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {"enabled": True, "schedule": "09:00"})
    scheduler.check()
    scheduler.on_done(_waiting_result())
    wait_id = scheduler_state.list_waiting(tasks)[0]["wait_id"]

    rendezvous = Barrier(2)
    fsync = os.fsync

    def sync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            rendezvous.wait(timeout=3)
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        with ThreadPoolExecutor(max_workers=2) as callers:
            def submit(text):
                return scheduler_state.submit_reply("", text, tasks, wait_id=wait_id)

            answers = ["first answer", "second answer"]
            submitted = list(callers.map(submit, answers))

    winners = [answer for answer, (ok, _) in zip(answers, submitted) if ok]
    assert len(winners) == 1
    assert scheduler_state.list_waiting(tasks)[0]["pending_reply"]

    restarted, _ = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, restarted)
    resumed = restarted.check()
    assert resumed.wait_id == wait_id and str(resumed) == winners[0]
    restarted.on_done(_waiting_result("Follow-up"))
    assert not scheduler_state.list_waiting(tasks)[0]["pending_reply"]


def test_late_reply_writer_cannot_erase_a_new_waits_reply(monkeypatch, tmp_path):
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {"enabled": True, "schedule": "09:00"})
    scheduler.check()
    scheduler.on_done(_waiting_result())
    first = scheduler_state.list_waiting(tasks)[0]["wait_id"]
    main_thread = get_ident()
    ready, release = Event(), Event()
    fsync = os.fsync

    def sync(fd):
        if get_ident() != main_thread and stat.S_ISREG(os.fstat(fd).st_mode):
            ready.set()
            if not release.wait(timeout=3):
                pytest.fail("reply publication was not released")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    with ThreadPoolExecutor(max_workers=1) as writer:
        late = writer.submit(scheduler_state.submit_reply, "", "late answer", tasks, wait_id=first)
        try:
            assert ready.wait(timeout=3)
            assert scheduler_state.submit_reply("", "first answer", tasks, wait_id=first)[0]
            assert str(scheduler.check()) == "first answer"
            scheduler.on_done(_waiting_result("Follow-up"))
            second = scheduler_state.list_waiting(tasks)[0]["wait_id"]
            assert scheduler_state.submit_reply("", "second answer", tasks, wait_id=second)[0]
        finally:
            release.set()
        assert not late.result()[0]
    resumed = scheduler.check()
    assert resumed.wait_id == second and str(resumed) == "second answer"


def test_legacy_waiting_reply_from_backup_can_resume(monkeypatch, tmp_path):
    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, scheduler)
    _write_task(tasks, "alpha", {"enabled": True, "schedule": "09:00"})
    run = scheduler.check()
    scheduler.on_done(_waiting_result())
    wait_id = scheduler_state.list_waiting(tasks)[0]["wait_id"]
    reply = tasks / "replies" / "alpha.json"
    reply.parent.mkdir()
    reply.write_text(json.dumps({
        "id": "restored-reply", "text": "restored answer", "run_id": run.run_id,
        "wait_id": wait_id, "waiting_epoch": 1,
    }))
    assert scheduler_state.list_waiting(tasks)[0]["pending_reply"]
    assert not scheduler_state.submit_reply("", "later answer", tasks, wait_id=wait_id)[0]
    resumed = scheduler.check()
    assert resumed.wait_id == wait_id and str(resumed) == "restored answer"
    assert not reply.exists()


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
    assert scheduler_state.list_waiting(tasks)[0]["pending_reply"]
    assert "待" not in message  # queued, not approved

    duplicate = scheduler_cmd.handle("reply run-1 批准", None)
    assert "✗" in duplicate
    assert "already queued" in duplicate


def _report(run, content=b"approved report"):
    Path(run.report_path).write_bytes(content)
    certificate = CompletionCertificate(
        task_id="agent-task", status="completed", reason="verified",
        evidence_count=1, verify_status="pass", verified_artifacts=(run.report_path,),
        artifact_digests={run.report_path: hashlib.sha256(content).hexdigest()},
    )
    return TerminalEvent(status=TerminalStatus.COMPLETED, certificate=certificate)


@pytest.fixture
def scheduled_delivery(monkeypatch, tmp_path):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks = _load_scheduler(monkeypatch, tmp_path)
    clock = _clock(monkeypatch, scheduler)
    target = {"channel": "telegram", "account_id": "123", "chat_id": "456"}
    monkeypatch.setenv("ZA_SCHED_DELIVERY_TARGETS", json.dumps({"owner": target}))
    task = {
        "enabled": True, "repeat": "once", "schedule": "09:00", "prompt": "report",
        "delivery": {"mode": "send", "target": "owner"},
    }
    _write_task(tasks, "report", task)
    attempts = []

    def send(target, filename, content, delivery_id):
        attempts.append((target, filename, content, delivery_id))
        return "receipt-77"

    monkeypatch.setattr(delivery, "send_report", send)
    return scheduler, tasks, task, clock, attempts


def test_drafts_are_verified_but_never_sent(scheduled_delivery):
    scheduler, tasks, task, clock, attempts = scheduled_delivery
    task.pop("delivery")
    task["repeat"] = "daily"
    _write_task(tasks, "report", task)
    first = scheduler.check()
    scheduler.on_done(_report(first))
    clock["ts"] += 86400
    second = scheduler.check()
    scheduler.on_done(_report(second))
    rows = scheduler_state.list_runs(tasks, task_id="report")
    assert [r["run_id"] for r in rows] == [second.run_id, first.run_id]
    assert all(r["delivery_status"] == "draft" and r["verification"] == "verified" for r in rows)
    assert not attempts


def test_send_requires_producing_evidence_for_the_unchanged_report(scheduled_delivery):
    scheduler, tasks, _, _, attempts = scheduled_delivery
    run = scheduler.check()
    event = _report(run)
    Path(run.report_path).write_text("not the certified content")
    scheduler.on_done(event)
    assert scheduler.check() is None
    row = scheduler_state.list_tasks(tasks)[0]
    assert (row["status"], row["verification"], row["delivery_status"]) == ("success", "failed", "blocked")
    assert not attempts


def test_dispatch_retry_survives_restart_without_running_agent(monkeypatch, tmp_path, scheduled_delivery):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, clock, attempts = scheduled_delivery
    send = delivery.send_report

    def offline(*args):
        attempts.append(args)
        raise delivery.DeliveryRetry("offline")

    monkeypatch.setattr(delivery, "send_report", offline)
    run = scheduler.check()
    scheduler.on_done(_report(run))
    row = scheduler_state.list_runs(tasks)[0]
    assert (row["status"], row["verification"], row["delivery_status"]) == ("success", "verified", "retry")
    assert row["next_delivery_at"] > clock["ts"]
    restarted, _ = _load_scheduler(monkeypatch, tmp_path)
    clock = _clock(monkeypatch, restarted, row["next_delivery_at"] - 1)
    monkeypatch.setattr(delivery, "send_report", send)
    assert restarted.check() is None and len(attempts) == 1
    clock["ts"] += 1
    assert restarted.check() is None
    assert restarted.check() is None
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[1][2] == b"approved report"
    updated = scheduler_state.list_tasks(tasks)[0]
    assert updated["run_id"] == run.run_id
    assert updated["receipt_id"] == "receipt-77" and updated["delivery_status"] == "sent"
    assert updated["delivery_attempts"] == 2


@pytest.mark.parametrize("decision", ["sent", "unsent"])
def test_unknown_requires_one_manual_decision(monkeypatch, scheduled_delivery, decision):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, clock, attempts = scheduled_delivery
    send = delivery.send_report

    def timeout(*args):
        attempts.append(args)
        raise TimeoutError("do not persist credentials")

    monkeypatch.setattr(delivery, "send_report", timeout)
    run = scheduler.check()
    scheduler.on_done(_report(run))
    monkeypatch.setattr(delivery, "send_report", send)
    clock["ts"] += 7200
    assert scheduler.check() is None and len(attempts) == 1
    row = scheduler_state.list_runs(tasks)[0]
    assert row["delivery_status"] == "unknown"
    assert "credentials" not in json.dumps(row)
    first_attempt = row["delivery_attempts"]
    assert not row["pending_decision"]
    assert scheduler_state.resolve_delivery(run.run_id, decision, tasks, expected_attempt=first_attempt)[0]
    assert scheduler_state.list_runs(tasks)[0]["pending_decision"]
    assert not scheduler_state.resolve_delivery(run.run_id, decision, tasks, expected_attempt=first_attempt)[0]
    assert scheduler.check() is None
    assert scheduler_state.list_runs(tasks)[0]["delivery_status"] == "sent"
    assert len(attempts) == (1 if decision == "sent" else 2)
    assert not scheduler_state.resolve_delivery(run.run_id, "unsent", tasks, expected_attempt=first_attempt)[0]


def test_late_delivery_decision_conflicts_after_previous_one_is_consumed(
    monkeypatch, scheduled_delivery,
):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, _, attempts = scheduled_delivery

    def inconclusive(*args):
        attempts.append(args)
        raise delivery.DeliveryUnknown("confirmation_required")

    monkeypatch.setattr(delivery, "send_report", inconclusive)
    run = scheduler.check()
    scheduler.on_done(_report(run))
    observed = scheduler_state.list_runs(tasks)[0]
    attempt = observed["delivery_attempts"]
    assert scheduler_state.resolve_delivery(run.run_id, "sent", tasks, expected_attempt=attempt)[0]

    staged, release = Event(), Event()
    fsync = os.fsync
    main_thread = get_ident()

    def pause_late_publish(fd):
        if get_ident() != main_thread and stat.S_ISREG(os.fstat(fd).st_mode):
            staged.set()
            if not release.wait(timeout=3):
                pytest.fail("decision publication was not released")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", pause_late_publish)
    with ThreadPoolExecutor(max_workers=1) as callers:
        late = callers.submit(
            scheduler_state.resolve_delivery, run.run_id, "unsent", tasks, expected_attempt=attempt,
        )
        try:
            assert staged.wait(timeout=3)
            assert scheduler.check() is None
        finally:
            release.set()
        assert not late.result()[0]

    assert not scheduler_state.decision_path(tasks, observed).exists()
    assert scheduler_state.list_runs(tasks)[0]["delivery_status"] == "sent"
    assert len(attempts) == 1


def test_windows_inbox_collision_uses_captured_error(monkeypatch, tmp_path):
    import ctypes

    source = tmp_path / "incoming"
    target = tmp_path / "existing"
    source.write_text("incoming")
    target.write_text("existing")

    def winerror(code=0):
        return FileExistsError(code, "already exists") if code == 183 else OSError(code, "unexpected")

    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: SimpleNamespace(
        MoveFileExW=lambda *args: 0,
    ), raising=False)
    monkeypatch.setattr(ctypes, "WinError", winerror, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 183, raising=False)
    monkeypatch.setattr(scheduler_state, "os", SimpleNamespace(name="nt"))

    assert not scheduler_state._install_inbox_file(source, target)
    assert target.read_text() == "existing"


def test_manual_decisions_are_attempt_bound_and_stop_at_retry_limit(monkeypatch, scheduled_delivery):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, _, attempts = scheduled_delivery

    def inconclusive(*args):
        attempts.append(args)
        raise delivery.DeliveryUnknown("confirmation_required")

    monkeypatch.setattr(delivery, "send_report", inconclusive)
    run = scheduler.check()
    scheduler.on_done(_report(run))
    for attempt in range(1, 5):
        current = scheduler_state.list_runs(tasks)[0]
        assert current["delivery_status"] == "unknown"
        assert current["delivery_attempts"] == attempt
        if attempt > 1:
            ok, message = scheduler_state.resolve_delivery(
                run.run_id, "sent", tasks, expected_attempt=attempt - 1,
            )
            assert not ok and "attempt" in message.lower()
            assert not scheduler_state.list_runs(tasks)[0]["pending_decision"]
        assert scheduler_state.resolve_delivery(
            run.run_id, "unsent", tasks, expected_attempt=attempt,
        )[0]
        assert scheduler.check() is None

    row = scheduler_state.list_runs(tasks)[0]
    assert (row["delivery_status"], row["delivery_error"]) == ("failed", "retry_limit")
    assert len(attempts) == 4


@pytest.mark.skipif(os.name == "nt", reason="Windows uses write-through rename instead of directory fsync")
def test_delivery_requires_directory_sync_of_the_sending_claim(monkeypatch, scheduled_delivery):
    scheduler, tasks, _, _, attempts = scheduled_delivery
    run = scheduler.check()
    fsync = os.fsync

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            if scheduler_state.list_runs(tasks)[0]["delivery_status"] == "sending":
                raise OSError("directory sync failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(OSError, match="directory sync failed"):
        scheduler.on_done(_report(run))
    assert not attempts


def test_current_abnormal_runs_and_unknowns_survive_the_history_limit(tmp_path):
    def row(run_id, name, started_at, status="success", delivery="draft"):
        return {
            "run_id": run_id, "name": name, "status": status, "started_at": started_at,
            "delivery_status": delivery, "delivery_attempts": 1,
        }

    runs = [
        row("latest", "daily", 7),
        row("recent", "healthy", 6),
        row("old", "daily", 5, status="failed"),
        row("unknown", "daily", 4, delivery="unknown"),
        row("failed", "failing", 3, status="failed"),
        row("blocked", "blocked", 2, delivery="blocked"),
    ]
    scheduler_state.save_state({
        "tasks": {
            name: {"run_id": run_id} for name, run_id in (
                ("daily", "latest"), ("healthy", "recent"), ("failing", "failed"), ("blocked", "blocked"),
            )
        },
        "runs": {run["run_id"]: run for run in runs},
    }, tmp_path)
    assert [run["run_id"] for run in scheduler_state.list_runs(tmp_path, limit=1)] == ["latest"]
    inbox = scheduler_state.list_runs(tmp_path, limit=1, include_unresolved=True)
    assert [(item["run_id"], item["is_current"]) for item in inbox] == [
        ("latest", True), ("unknown", False), ("failed", True), ("blocked", True),
    ]


@pytest.mark.parametrize("change", ["recipient", "disable", "replace", "revoke"])
def test_retry_checks_live_authorization_and_content(monkeypatch, scheduled_delivery, change):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, task, clock, attempts = scheduled_delivery
    send = delivery.send_report

    def offline(*args):
        raise delivery.DeliveryRetry("offline")

    monkeypatch.setattr(delivery, "send_report", offline)
    run = scheduler.check()
    scheduler.on_done(_report(run))
    monkeypatch.setattr(delivery, "send_report", send)
    if change == "recipient":
        monkeypatch.setenv("ZA_SCHED_DELIVERY_TARGETS", json.dumps({
            "owner": {"channel": "telegram", "account_id": "123", "chat_id": "999"},
        }))
    elif change == "disable":
        task["enabled"] = False
    elif change == "replace":
        Path(run.report_path).write_bytes(b"different bytes")
    else:
        task.pop("delivery")
    _write_task(tasks, "report", task)
    clock["ts"] += 1200
    assert scheduler.check() is None
    assert scheduler_state.list_runs(tasks)[0]["delivery_status"] == "blocked"
    assert not attempts


def test_run_budget_excludes_wait_time_and_does_not_retry(scheduled_delivery):
    scheduler, tasks, task, clock, attempts = scheduled_delivery
    task["budget_seconds"] = 25
    _write_task(tasks, "report", task)
    run = scheduler.check()
    assert run.budget_seconds == 25
    clock["ts"] -= 90
    clock["monotonic"] += 10
    scheduler.on_done(_waiting_result())
    assert scheduler_state.submit_reply("report", "yes", tasks, run_id=run.run_id)[0]
    clock["ts"] += 3600
    clock["monotonic"] += 3600
    resumed = scheduler.check()
    assert resumed.run_id == run.run_id and resumed.budget_seconds == 15
    scheduler.on_done(TerminalEvent(status=TerminalStatus.BUDGET_EXHAUSTED, reason="scheduled_budget_exhausted"))
    clock["ts"] += 1200
    assert scheduler.check() is None
    assert scheduler_state.list_runs(tasks)[0]["status"] == "budget_exhausted"
    assert not attempts


def test_delivery_before_resume_does_not_consume_execution_budget(monkeypatch, scheduled_delivery):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, clock, _ = scheduled_delivery
    send = delivery.send_report

    def offline(*args):
        raise delivery.DeliveryRetry("not sent")

    monkeypatch.setattr(delivery, "send_report", offline)
    report = scheduler.check()
    scheduler.on_done(_report(report))

    _write_task(tasks, "waiting", {"enabled": True, "schedule": "09:00", "budget_seconds": 25})
    run = scheduler.check()
    clock["monotonic"] += 5
    scheduler.on_done(_waiting_result())
    assert scheduler_state.submit_reply("waiting", "yes", tasks, run_id=run.run_id)[0]

    def slow_delivery(*args):
        clock["ts"] += 100
        clock["monotonic"] += 100
        return send(*args)

    monkeypatch.setattr(delivery, "send_report", slow_delivery)
    clock["ts"] += 120
    resumed = scheduler.check()
    assert resumed.budget_seconds == 20
    clock["ts"] += 4
    clock["monotonic"] += 4
    scheduler.on_done(_waiting_result("Follow-up"))
    assert scheduler_state.submit_reply("waiting", "yes", tasks, run_id=run.run_id)[0]
    resumed = scheduler.check()
    assert resumed.budget_seconds == 16

    clock["ts"] += 100
    clock["monotonic"] += 100
    resumed.execution_elapsed = 2
    scheduler.on_done(_waiting_result("Last question"))
    assert scheduler_state.submit_reply("waiting", "yes", tasks, run_id=run.run_id)[0]
    assert scheduler.check().budget_seconds == 14


def test_process_loss_during_send_requires_reconciliation(monkeypatch, tmp_path, scheduled_delivery):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, _, _, attempts = scheduled_delivery
    send = delivery.send_report

    def lose_receipt(*args):
        send(*args)
        raise SystemExit(1)

    monkeypatch.setattr(delivery, "send_report", lose_receipt)
    run = scheduler.check()
    with pytest.raises(SystemExit):
        scheduler.on_done(_report(run))
    monkeypatch.setattr(delivery, "send_report", send)
    restarted, _ = _load_scheduler(monkeypatch, tmp_path)
    _clock(monkeypatch, restarted, START_TS + 120)
    assert restarted.check() is None
    assert scheduler_state.list_runs(tasks)[0]["delivery_status"] == "unknown"
    assert len(attempts) == 1


def test_retry_limit_does_not_discard_the_next_occurrence(monkeypatch, scheduled_delivery):
    from zero_agent.extensions.builtin.channels import delivery

    scheduler, tasks, task, clock, attempts = scheduled_delivery
    task["repeat"] = "every_2m"
    _write_task(tasks, "report", task)

    def overloaded(*args):
        if args[2] == b"first":
            attempts.append(args)
            raise delivery.DeliveryRetry("not accepted")
        return "second-receipt"

    monkeypatch.setattr(delivery, "send_report", overloaded)
    first = scheduler.check()
    scheduler.on_done(_report(first, b"first"))
    clock["ts"] += 120
    second = scheduler.check()
    scheduler.on_done(_report(second, b"second"))
    task["repeat"] = "once"
    _write_task(tasks, "report", task)
    for _ in range(4):
        clock["ts"] += 1200
        assert scheduler.check() is None
    latest, previous = scheduler_state.list_runs(tasks)
    assert latest["receipt_id"] == "second-receipt"
    assert previous["delivery_status"] == "failed"
    assert len(attempts) == 4
    assert scheduler_state.list_tasks(tasks)[0]["delivery_status"] == "sent"


def test_corrupt_ledger_does_not_replay_completed_work(scheduled_delivery):
    scheduler, tasks, _, _, attempts = scheduled_delivery
    run = scheduler.check()
    scheduler.on_done(_report(run))
    (tasks / ".state.json").write_text("{")
    with pytest.raises(ValueError, match="ledger"):
        scheduler.check()
    assert len(attempts) == 1


def test_cancelled_and_unverified_runs_cannot_dispatch(scheduled_delivery):
    scheduler, tasks, task, clock, attempts = scheduled_delivery
    task["repeat"] = "daily"
    _write_task(tasks, "report", task)
    first = scheduler.check()
    Path(first.report_path).write_text("left by a stopped task")
    scheduler.on_done(TerminalEvent(status=TerminalStatus.CANCELLED))
    assert scheduler.check() is None
    clock["ts"] += 86400
    second = scheduler.check()
    Path(second.report_path).write_text("no producer evidence")
    scheduler.on_done(TerminalEvent(status=TerminalStatus.COMPLETED))
    latest, earlier = scheduler_state.list_runs(tasks)
    assert earlier["status"] == "cancelled"
    assert latest["verification"] == "unverified"
    assert latest["delivery_status"] == "blocked"
    assert attempts == []


def test_delivery_intent_frozen_before_wait_cannot_be_added_by_editing_task(scheduled_delivery):
    scheduler, tasks, task, _, attempts = scheduled_delivery
    draft = {**task, "delivery": {"mode": "draft"}}
    _write_task(tasks, "report", draft)
    first = scheduler.check()
    scheduler.on_done(_waiting_result())
    _write_task(tasks, "report", task)
    assert scheduler_state.submit_reply("report", "continue", tasks, run_id=first.run_id)[0]
    resumed = scheduler.check()
    scheduler.on_done(_report(resumed))
    assert scheduler_state.list_runs(tasks)[0]["delivery_status"] == "draft"
    assert not attempts


def test_scheduled_report_uses_real_agent_certificate(monkeypatch, scheduled_delivery):
    """Exercise tool evidence, completion, reflect runner and delivery together."""
    from zero_agent.core.agent import ZeroAgent
    from zero_agent.core.config import AgentConfig, LLMBackendConfig
    from zero_agent.llm.base import MockFunction, MockResponse, MockToolCall
    from zero_agent.runners.reflect_runner import ReflectRunner

    scheduler, tasks, _, _, attempts = scheduled_delivery
    run = scheduler.check()
    agent = ZeroAgent(config=AgentConfig(
        workspace_dir=str(tasks), sessions_dir=str(tasks / "sessions"),
        memory_dir=str(tasks / "memory"), extensions_enabled=False,
        llm_backends={"default": LLMBackendConfig("default", "openai", "test", "http://127.0.0.1:1", "local")},
        max_turns=3,
    ))
    replies = iter([
        ("file_write", {"path": run.report_path, "content": "# Approved"}),
        ("complete_task", {"answer": "ready", "evidence_refs": [1]}),
    ])

    def chat(**kwargs):
        name, payload = next(replies)
        yield ""
        return MockResponse(tool_calls=[
            MockToolCall(MockFunction(name, json.dumps(payload)), id=name),
        ], stop_reason="tool_use")

    monkeypatch.setattr(agent.client, "chat", chat)
    try:
        runner = ReflectRunner(agent, scheduler.__file__, agent_factory=lambda: agent)
        scheduler.on_done(runner._run_scheduled(run))
    finally:
        agent.close()
    row = scheduler_state.list_runs(tasks)[0]
    assert (row["status"], row["verification"], row["receipt_id"]) == ("success", "verified", "receipt-77")
    assert attempts[0][2].strip() == b"# Approved"


def test_scheduled_child_history_is_per_run_and_not_a_process_control_channel(scheduled_delivery):
    from types import SimpleNamespace
    from zero_agent.runners.reflect_runner import ReflectRunner
    from zero_agent.utils.subagent_registry import append_subagent_event

    scheduler, tasks, _, _, _ = scheduled_delivery
    run = scheduler.check()
    legacy = tasks / "children" / (hashlib.sha256(run.run_id.encode()).hexdigest() + ".jsonl")
    assert append_subagent_event(str(legacy), {
        "id": "legacy", "parent_id": run.run_id, "status": "failed",
    })

    class Parent:
        config = SimpleNamespace(workspace_dir=str(tasks), _desktop_agent_id="outer")

        def run(self, task, **kwargs):
            path = self.config._desktop_subagent_registry_path
            child = {"id": "child-1", "parent_id": self.config._desktop_agent_id,
                     "status": "running", "task_dir": "private-path"}
            assert append_subagent_event(path, child)
            assert append_subagent_event(path, dict(child, status="completed"))
            assert append_subagent_event(path, dict(child, id="other", parent_id="unrelated"))
            yield "ok"
            return _report(run)

    parent = Parent()
    scheduler.on_done(ReflectRunner(parent, scheduler.__file__)._run_scheduled(run))
    assert parent.config._desktop_agent_id == "outer"
    row = scheduler_state.list_runs(tasks)[0]
    assert row["children"] == {"completed": 1, "failed": 1}
    assert "private-path" not in json.dumps(row)
