"""Operator views of scheduler outcomes through the CLI and Web2."""

import pytest
from aiohttp.test_utils import TestClient, TestServer

from zero_agent.frontends import desktop_bridge
from zero_agent.frontends.commands import scheduler_cmd
from zero_agent.reflect import scheduler_state


@pytest.fixture
def scheduled_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", str(tmp_path))
    for name in ("morning", "weekly"):
        (tmp_path / f"{name}.json").write_text('{"enabled":true,"schedule":"09:00"}')
    report = {
        "name": "morning", "status": "success", "verification": "verified",
        "target": "owner", "delivery_attempts": 1, "_fingerprint": "private-target-data",
    }
    scheduler_state.save_state({
        "tasks": {
            "morning": {"run_id": "run B  report", "last_status": "success"},
            "weekly": {"run_id": "run-C", "last_status": "success"},
        },
        "runs": {
            "run-A": dict(report, run_id="run-A", started_at=1735689600, finished_at=1735689610,
                          delivery_status="sent", receipt_id="receipt-77"),
            "run B  report": dict(report, run_id="run B  report", started_at=1735776000, finished_at=1735776010,
                          delivery_status="unknown", delivery_error="timeout"),
            "run-C": dict(report, name="weekly", run_id="run-C", started_at=1735862400,
                          delivery_status="retry", delivery_attempts=2, next_delivery_at=1735866000),
        },
    }, tmp_path)


def test_status_distinguishes_execution_verification_and_delivery(scheduled_runs):
    status = scheduler_cmd.handle("", None)
    assert "morning @ 09:00" in status
    assert "run=run B  report" in status and "execution=success" in status
    assert "verification=verified" in status and "delivery=unknown" in status
    assert "attempts=1" in status and "target=owner" in status and "timeout" in status
    assert "Check the destination" in status
    assert "/scheduler resolve 1 run B  report sent|unsent" in status
    assert "delivery=retry" in status and "attempts=2" in status
    assert "2025-01-03T01:00:00Z" in status
    assert "resolve 2 run-C" not in status
    assert "/scheduler runs [task]" in status


def test_history_includes_old_run_ids_and_filters_by_task(scheduled_runs):
    history = scheduler_cmd.handle("runs", None)
    assert history.index("run-C") < history.index("run B  report") < history.index("run-A")
    morning = scheduler_cmd.handle("runs morning", None)
    assert "run-C" not in morning
    assert "run B  report" in morning and "delivery=unknown" in morning
    assert "run-A" in morning and "receipt=receipt-77" in morning
    assert "2025-01-01T00:00:00Z" in morning
    assert "private-target-data" not in history
    assert "No scheduled runs" in scheduler_cmd.handle("runs nonexistent", None)


def test_cli_history_lists_old_unresolved_attempts_beyond_the_recent_window(scheduled_runs):
    state = scheduler_state.load_state()
    current = state["runs"]["run B  report"]
    for i in range(21):
        run_id = f"new-{i:02d}"
        state["runs"][run_id] = dict(
            current, run_id=run_id, started_at=current["started_at"] + i + 1, delivery_status="sent",
        )
    state["tasks"]["morning"]["run_id"] = "new-20"
    scheduler_state.save_state(state)

    morning = scheduler_cmd.handle("runs morning", None)
    assert "/scheduler resolve 1 run B  report sent|unsent" in morning
    assert "run=run B  report" not in scheduler_cmd.handle("runs weekly", None)
    assert "run=new-00" not in morning and "run=run-A" not in morning


@pytest.mark.parametrize("decision", ["sent", "unsent"])
def test_resolve_queues_only_an_explicit_decision_on_an_unknown_run(scheduled_runs, decision):
    for invalid in ("resolve run B  report", "resolve run B  report sent", "resolve 1 run B  report resend"):
        assert "Usage: /scheduler resolve <attempt> <run_id> sent|unsent" in scheduler_cmd.handle(invalid, None)
    assert "✗" in scheduler_cmd.handle("resolve 2 run-C unsent", None)
    assert "✗" in scheduler_cmd.handle("resolve 2 run B  report sent", None)
    result = scheduler_cmd.handle(f"resolve 1 run B  report {decision}", None)
    assert "✓" in result and "queued" in result
    assert "✗" in scheduler_cmd.handle("resolve 1 run B  report sent", None)
    # The command does not deliver anything or prematurely claim confirmation.
    latest = scheduler_state.list_runs(task_id="morning")[0]
    assert latest["delivery_status"] == "unknown" and latest["delivery_attempts"] == 1


@pytest.mark.asyncio
async def test_web_status_history_and_resolution_require_bridge_auth(scheduled_runs):
    security = desktop_bridge.BridgeSecurity(
        host="127.0.0.1", port=14168, token="test-only", token_explicit=True,
        allowed_origins=frozenset({"http://127.0.0.1:14168"}), allow_remote=False,
    )
    headers = {"Authorization": "Bearer test-only"}
    history = {"command": "/scheduler", "args": "runs morning"}
    decision = {"command": "/scheduler", "args": "resolve 1 run B  report unsent"}
    async with TestClient(TestServer(desktop_bridge.create_app(security=security))) as client:
        assert (await client.get("/scheduler")).status == 401
        for body in (history, decision):
            assert (await client.post("/slash/resolve", json=body)).status == 401

        response = await client.get("/scheduler", headers=headers)
        assert response.status == 200
        assert "private-target-data" not in await response.text()
        first = (await response.json())["tasks"][0]
        assert first["run_id"] == "run B  report" and first["delivery_status"] == "unknown"

        response = await client.post("/slash/resolve", json=history, headers=headers)
        assert response.status == 200
        data = await response.json()
        assert "prompt" not in data
        assert "run-A" in data["message"] and "run-C" not in data["message"]
        assert "resolve 1 run B  report sent|unsent" in data["message"]

        for args in ("resolve run B  report unsent", "resolve 1 run B  report resend",
                     "resolve 1 run-A unsent", "resolve 2 run B  report unsent"):
            response = await client.post(
                "/slash/resolve", json={"command": "/scheduler", "args": args}, headers=headers,
            )
            assert response.status == 400 and not (await response.json())["ok"]
        response = await client.post("/slash/resolve", json=decision, headers=headers)
        assert response.status == 200
        assert "queued" in (await response.json())["message"]
        assert "✗" in scheduler_cmd.handle("resolve 1 run B  report sent", None)
