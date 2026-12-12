"""Tests for the desktop bridge ZeroAgent contract."""

from __future__ import annotations

import inspect
import asyncio
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.frontends import desktop_bridge


@pytest.fixture(autouse=True)
def isolate_desktop_bridge_config(monkeypatch, tmp_path):
    """Keep bridge tests from reading or writing the user's real session store."""
    config = AgentConfig(
        llm_backends={
            "default": LLMBackendConfig(
                name="default",
                provider="openai",
                api_key="test",
                api_base="https://x",
                model="m",
            )
        },
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    (tmp_path / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)



def test_desktop_bridge_source_uses_zeroagent_entrypoint() -> None:
    source = inspect.getsource(desktop_bridge)
    assert ("agent" + "main") not in source
    assert ("za" + "_adapter") not in source


def test_bridge_tests_never_write_the_production_session_store(tmp_path) -> None:
    """Guard: a stray AgentManager() in a bridge test must stay in tmp_path."""
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "hello")
    assert manager.sessions_dir == str(tmp_path / "sessions")
    assert (tmp_path / "sessions" / "sessions.sqlite3").exists()


def test_new_desktop_sessions_inherit_the_current_model_selection() -> None:
    manager = desktop_bridge.AgentManager()
    manager.current_model_override = "alternate"

    session = manager.create_session()

    assert session.model_override == "alternate"


def test_explicit_new_session_model_becomes_the_next_session_selection() -> None:
    manager = desktop_bridge.AgentManager()

    first = manager.create_session(model_override="alternate")
    second = manager.create_session()

    assert first.model_override == "alternate"
    assert second.model_override == "alternate"


def test_web_frontend_folds_tool_markers() -> None:
    root = Path(__file__).resolve().parents[1] / "zero_agent" / "frontends"
    app_source = (root / "desktop" / "static" / "app.js").read_text(encoding="utf-8")

    assert r"^TURN\s+\d+\s*:\s*TOOL:" in app_source
    assert "return { kind: 'TOOL_CALL'" in app_source
    assert "return kind !== 'agent_message_chunk';" in app_source
    assert "stripVisibleToolProtocol" in app_source

def test_frontend_message_reconciliation_regression() -> None:
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node.js is required for the frontend reconciliation regression"
    script = root / "tests" / "frontend_message_reconciliation.test.js"
    result = subprocess.run(
        [node, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node regression failed:\n{result.stdout}\n{result.stderr}"


def test_frontend_markdown_math_regression() -> None:
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node.js is required for the frontend Markdown regression"
    script = root / "tests" / "frontend_markdown.test.js"
    result = subprocess.run(
        [node, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node Markdown regression failed:\n{result.stdout}\n{result.stderr}"


def test_frontend_session_sidebar_regression() -> None:
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node.js is required for the frontend session sidebar regression"
    script = root / "tests" / "frontend_session_sidebar.test.js"
    result = subprocess.run(
        [node, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node session sidebar regression failed:\n{result.stdout}\n{result.stderr}"
def test_frontend_agents_panel_regression() -> None:
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node.js is required for the frontend agents panel regression"
    script = root / "tests" / "frontend_agents.test.js"
    result = subprocess.run(
        [node, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node agents panel regression failed:\n{result.stdout}\n{result.stderr}"



def test_desktop_session_deletion_uses_atomic_replacement() -> None:
    root = Path(__file__).resolve().parents[1] / "zero_agent" / "frontends" / "desktop" / "static"
    app_source = (root / "app.js").read_text(encoding="utf-8")
    adapter_source = (root / "za-web.js").read_text(encoding="utf-8")

    assert "window.zeroAgent.rpc('session/replace'" in app_source
    assert "const sessionDeletionPromises = new Map();" in app_source
    assert "const pending = sessionDeletionPromises.get(id);" in app_source
    assert "sessionDeletionPromises.set(id, deletion);" in app_source
    assert "case 'session/replace'" in adapter_source
    assert "/replace`, { method: 'POST' }" in adapter_source


def test_desktop_session_deletion_is_keyboard_accessible() -> None:
    root = Path(__file__).resolve().parents[1] / "zero_agent" / "frontends" / "desktop" / "static"
    stylesheet = (root / "styles.css").read_text(encoding="utf-8")

    assert ".session-item:focus-within .session-delete" in stylesheet
    assert ".session-item .session-delete:focus-visible" in stylesheet


def test_desktop_session_delete_button_has_an_accessible_name() -> None:
    root = Path(__file__).resolve().parents[1] / "zero_agent" / "frontends" / "desktop" / "static"
    app_source = (root / "app.js").read_text(encoding="utf-8")

    assert "deleteBtn.setAttribute('aria-label'" in app_source


def test_desktop_sessions_own_distinct_logs_and_delete_only_their_own(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    first = manager.create_session()
    second = manager.create_session()
    assert first.log_path != second.log_path
    Path(first.log_path).write_text("first", encoding="utf-8")
    Path(second.log_path).write_text("second", encoding="utf-8")
    manager.delete_session(first.id)
    assert not Path(first.log_path).exists()
    assert Path(second.log_path).read_text(encoding="utf-8") == "second"
def test_deleting_active_session_selects_newest_remaining_and_persists(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test",
            api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    oldest = manager.create_session()
    active = manager.create_session()
    newest = manager.create_session()
    for session in (oldest, active, newest):
        manager.add_message(session, "user", "hello")
    oldest.updated_at = 10.0
    active.updated_at = 20.0
    newest.updated_at = 30.0
    manager.active_session_id = active.id
    manager._persist_sessions()
    manager.delete_session(active.id)
    assert manager.active_session_id == newest.id
    restored = desktop_bridge.AgentManager()
    assert restored.active_session_id == newest.id


def test_sqlite_session_messages_and_metadata_survive_manager_restart(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    first = desktop_bridge.AgentManager()
    session = first.create_session()
    first.add_message(session, "user", "hello")
    first.add_message(session, "assistant", "world")
    session.token_usage = {"input": 12, "output": 4}
    session.plan_path = "/tmp/plan.md"
    session.plan_status = "ready"
    session.plan_task = "build it"
    first._persist_sessions(raise_on_error=True)

    restored = desktop_bridge.AgentManager()
    loaded = restored.sessions[session.id]

    assert [message["content"] for message in loaded.messages] == ["hello", "world"]
    assert loaded.title == "hello"
    assert loaded.token_usage["input"] == 12
    assert loaded.plan_path == "/tmp/plan.md"
    assert loaded.plan_status == "ready"
    assert loaded.plan_task == "build it"
    assert loaded.status == "idle"
    assert loaded.agent is None
    assert loaded.thread is None
    assert loaded.partial is None



def test_add_message_rolls_back_memory_when_sqlite_write_fails(monkeypatch, tmp_path):
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()
    manager.add_message(session, "user", "existing")
    before = (session.msg_seq, list(session.messages), session.title, session.updated_at)

    def fail_append(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(manager.session_store, "append_message", fail_append)

    with pytest.raises(OSError, match="database unavailable"):
        manager.add_message(session, "assistant", "new")

    assert session.msg_seq == before[0]
    assert session.messages == before[1]
    assert session.title == before[2]
    assert session.updated_at == before[3]


def test_metadata_persistence_failure_restores_last_durable_session_state(
    monkeypatch,
    tmp_path,
):
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()
    manager.add_message(session, "user", "durable")
    session.status = "running"
    session.last_error = "transient"
    session.sub_agents = [{"id": "agent", "status": "running"}]

    def fail_sync(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(manager.session_store, "sync_sessions", fail_sync)

    with pytest.raises(OSError, match="database unavailable"):
        manager._persist_sessions()

    assert session.status == "idle"
    assert session.last_error == ""
    assert session.sub_agents == []




def test_persisted_desktop_session_regenerates_owned_log_path(tmp_path) -> None:

    sid = "sess-123456789abc"
    sess = desktop_bridge._session_from_persisted({"id": sid}, str(tmp_path))
    assert sess.log_path == desktop_bridge._desktop_log_path(str(tmp_path), sid)
    legacy = desktop_bridge._session_from_persisted({"id": "legacy", "log_pid": 123}, str(tmp_path))
    assert legacy.log_path is None


def test_agent_manager_replaces_session_atomically_and_idempotently(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    session_manager = desktop_bridge.AgentManager()
    original = session_manager.create_session(cwd="/tmp/original")

    first = session_manager.replace_session(original.id)
    retried = session_manager.replace_session(original.id)

    assert first["replacedSessionId"] == original.id
    assert first["session"]["id"] != original.id
    assert retried == first
    assert original.id not in session_manager.sessions
    assert list(session_manager.sessions) == [first["session"]["id"]]


def test_replacing_active_session_deletes_owned_log_and_updates_active_id(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    original = manager.create_session()
    Path(original.log_path).write_text("private", encoding="utf-8")

    result = manager.replace_session(original.id)

    assert not Path(original.log_path).exists()
    assert manager.active_session_id == result["sessionId"]



def test_deleted_session_does_not_start_delayed_agent(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.delete_session(sess.id)
    started = False

    def make_agent(_sess):
        nonlocal started
        started = True
        raise AssertionError("deleted session must not create an agent")

    monkeypatch.setattr(manager, "make_agent", make_agent)
    manager.run_agent_turn(sess, "late")

    assert started is False

def test_status_payload_exposes_zeroagent_fields() -> None:
    manager = desktop_bridge.AgentManager()
    assert manager.workspace_dir
    assert manager.config_path




def test_session_replacement_http_endpoint_is_idempotent() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            headers = {"Authorization": "Bearer secret"}
            created = await client.post("/session/new", json={}, headers=headers)
            created_payload = await created.json()
            session_id = created_payload["sessionId"]

            first = await client.post(f"/session/{session_id}/replace", headers=headers)
            first_payload = await first.json()
            retry = await client.post(f"/session/{session_id}/replace", headers=headers)
            retry_payload = await retry.json()

            assert first.status == 200
            assert retry.status == 200
            assert retry_payload == first_payload
            assert first_payload["sessionId"] != session_id
        finally:
            await client.close()

    asyncio.run(run())


def test_session_deletion_http_endpoint_is_idempotent() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            headers = {"Authorization": "Bearer secret"}
            created = await client.post("/session/new", json={}, headers=headers)
            session_id = (await created.json())["sessionId"]

            first = await client.delete(f"/session/{session_id}", headers=headers)
            first_payload = await first.json()
            retry = await client.delete(f"/session/{session_id}", headers=headers)
            retry_payload = await retry.json()

            assert first.status == 200
            assert retry.status == 200
            assert retry_payload == first_payload
        finally:
            await client.close()

    asyncio.run(run())


def test_session_idempotency_records_share_one_lru_window(monkeypatch) -> None:
    monkeypatch.setattr(desktop_bridge, "MAX_SESSION_IDEMPOTENCY_RESULTS", 2)
    session_manager = desktop_bridge.AgentManager()
    first, second, third = (session_manager.create_session() for _ in range(3))

    session_manager.delete_session(first.id)
    session_manager.replace_session(second.id)
    assert session_manager.delete_session(first.id)["sessionId"] == first.id
    session_manager.delete_session(third.id)

    assert list(session_manager.session_idempotency_results) == [
        ("delete", first.id),
        ("delete", third.id),
    ]
    with pytest.raises(web.HTTPNotFound):
        session_manager.replace_session(second.id)
def test_agent_manager_uses_configured_workspace_and_sessions(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={
            "default": LLMBackendConfig(
                name="default",
                provider="openai",
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                model="gpt-test",
            ),
        },
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "workspace" / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)

    manager = desktop_bridge.AgentManager()

    assert manager.workspace_dir == str(tmp_path / "workspace")
    assert manager.sessions_dir == str(tmp_path / "workspace" / "sessions")
    assert manager.config["workspace_dir"] == str(tmp_path / "workspace")
    assert "api_key" not in manager.config["llm_backends"]["default"]


def test_model_profiles_come_from_agent_runner(monkeypatch) -> None:
    expected = [{
        "index": 0,
        "llmNo": 0,
        "id": "default",
        "name": "default",
        "model": "model",
        "displayName": "default/model",
        "active": True,
    }]

    class DummyRunner:
        def __init__(self, _agent):
            pass

        def list_llm_profiles(self):
            return expected

    monkeypatch.setattr(desktop_bridge, "ZeroAgent", lambda *args, **kwargs: object())
    monkeypatch.setattr(desktop_bridge, "AgentRunner", DummyRunner)

    assert desktop_bridge.AgentManager().list_model_profiles() == expected
def test_session_token_usage_has_cache_fields_and_typed_persisted_defaults() -> None:
    defaults = desktop_bridge.Session(id="sess-123456789abc").token_usage
    assert defaults == {
        "input": 0,
        "output": 0,
        "total": 0,
        "contextEstimated": False,
        "limit": 200000,

        "cacheRead": 0,
        "cacheCreation": 0,
        "cacheMiss": 0,
        "cacheHitRate": 0.0,
        "cacheMetricsAvailable": False,
    }
    restored = desktop_bridge._session_from_persisted({
        "id": "sess-123456789abc",
        "token_usage": {"input": "bad", "cacheRead": 80, "cacheHitRate": "bad"},
    })
    assert restored.token_usage["input"] == 0
    assert restored.token_usage["cacheRead"] == 80
    assert restored.token_usage["cacheHitRate"] == 0.0
    assert restored.token_usage["cacheMetricsAvailable"] is False


def test_sync_token_usage_maps_cache_stats_without_losing_context() -> None:
    class FakeConfig:
        context_window = 12345

    class FakeClient:
        config = FakeConfig()
        _context_window = 12345
        system = "system prompt"
        history = [{"role": "user", "content": "hello"}]
        usage_stats = {
            "total_input_tokens": 111,
            "total_output_tokens": 22,
            "total_cache_read_tokens": 80,
            "total_cache_creation_tokens": 10,
            "total_cache_miss_tokens": 20,
            "cache_hit_rate": 80.0,
            "cache_metrics_available": True,
            "last_prompt_tokens": 321,
        }

    class FakeAgent:
        client = FakeClient()

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    sess.agent = type("Runner", (), {"_agent": FakeAgent()})()
    manager._sync_token_usage(sess)
    assert sess.token_usage["input"] == 111
    assert sess.token_usage["output"] == 22
    assert sess.token_usage["cacheRead"] == 80
    assert sess.token_usage["cacheCreation"] == 10
    assert sess.token_usage["cacheMiss"] == 20
    assert sess.token_usage["cacheHitRate"] == 80.0
    assert sess.token_usage["cacheMetricsAvailable"] is True
    assert sess.token_usage["limit"] == 12345
    assert sess.token_usage["total"] == 321


def test_sync_token_usage_falls_back_to_history_estimate() -> None:
    class FakeClient:
        config = type("Config", (), {"context_window": 200000})()
        history = [{"role": "user", "content": "hello"}]
        system = ""
        usage_stats = {"total_input_tokens": 1, "total_output_tokens": 2}

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    sess.agent = type("Runner", (), {"_agent": type("Agent", (), {"client": FakeClient()})()})()
    manager._sync_token_usage(sess)

    assert sess.token_usage["total"] == 12
    assert sess.token_usage["contextEstimated"] is True


def test_sync_token_usage_marks_cache_metadata_unavailable() -> None:
    class FakeClient:
        config = type("Config", (), {"context_window": 200000})()
        history = []
        system = ""
        usage_stats = {"total_input_tokens": 1, "total_output_tokens": 2}

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    sess.agent = type("Runner", (), {"_agent": type("Agent", (), {"client": FakeClient()})()})()
    manager._sync_token_usage(sess)
    assert sess.token_usage["cacheRead"] == 0
    assert sess.token_usage["cacheCreation"] == 0
    assert sess.token_usage["cacheMiss"] == 0
    assert sess.token_usage["cacheHitRate"] == 0.0
    assert sess.token_usage["cacheMetricsAvailable"] is False


def test_create_app_exposes_desktop_http_contract() -> None:
    app = desktop_bridge.create_app()
    routes = {
        (route.method, route.resource.canonical)
        for route in app.router.routes()
        if route.resource is not None
    }

    assert ("GET", "/status") in routes
    assert ("POST", "/system/restart") in routes
    assert ("GET", "/channels") in routes
    assert ("POST", "/channels/{channel_id}/start") in routes
    assert ("POST", "/channels/{channel_id}/stop") in routes
    assert ("POST", "/channels/{channel_id}/link") in routes
    assert ("GET", "/channels/{channel_id}/config") in routes
    assert ("POST", "/channels/{channel_id}/config") in routes
    assert ("POST", "/channels/wechat/login") in routes
    assert ("GET", "/channels/wechat/login/{session_id}") in routes
    assert ("POST", "/channels/wechat/login/{session_id}/cancel") in routes
    assert ("GET", "/config") in routes
    assert ("POST", "/config") in routes
    assert ("GET", "/model-profiles") in routes
    assert ("GET", "/slash/commands") in routes
    assert ("GET", "/history/sessions") in routes
    assert ("POST", "/history/resume") in routes
    assert ("GET", "/sessions") in routes
    assert ("POST", "/session/new") in routes
    assert ("GET", "/session/{sid}") in routes
    assert ("DELETE", "/session/{sid}") in routes
    assert ("POST", "/session/{sid}/replace") in routes
    assert ("POST", "/session/{sid}/prompt") in routes
    assert ("GET", "/session/{sid}/messages") in routes
    assert ("GET", "/session/{sid}/image") in routes
    assert ("GET", "/session/{sid}/file") in routes
    assert ("POST", "/session/{sid}/cancel") in routes
    assert ("POST", "/session/{sid}/plan") in routes
    assert ("POST", "/session/{sid}/plan/execute") in routes
    assert ("POST", "/session/{sid}/model") in routes
    assert ("POST", "/session/{sid}/group") in routes
    assert ("GET", "/groups") in routes
    assert ("POST", "/groups") in routes
    assert ("DELETE", "/groups/{gid}") in routes
    assert ("GET", "/session/{sid}/agents") in routes
    assert ("POST", "/session/{sid}/agents/{aid}/cancel") in routes
    assert ("GET", "/ws") in routes



def _bridge_security(token: str = "secret", origin: str = "http://127.0.0.1:14168") -> desktop_bridge.BridgeSecurity:
    return desktop_bridge.BridgeSecurity(
        host="127.0.0.1",
        port=14168,
        token=token,
        token_explicit=True,
        allowed_origins=frozenset({origin}),
        allow_remote=False,
    )
async def _open_test_client(
    security: desktop_bridge.BridgeSecurity | None = None,
    wechat_qr_manager=None,
) -> TestClient:
    client = TestClient(TestServer(desktop_bridge.create_app(
        security=security or _bridge_security(),
        wechat_qr_manager=wechat_qr_manager,
    )))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_system_restart_endpoint_requests_hot_restart(monkeypatch):
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        desktop_bridge.manager,
        "request_hot_restart",
        lambda reason, reset_budget=False: calls.append((reason, reset_budget)),
    )
    client = await _open_test_client()
    try:
        response = await client.post(
            "/system/restart",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()
        assert response.status == 200
        assert payload == {"ok": True, "restarting": True}
        assert calls == [("manual", True)]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channels_endpoint_returns_status_without_credentials(monkeypatch):
    from zero_agent.frontends import desktop_commands

    rows = [{
        "id": "telegram",
        "label": "Telegram",
        "module": "bots/telegram_app.py",
        "source": "telegram",
        "configured": True,
        "requiredKeys": ["tg_bot_token"],
        "running": False,
        "pid": None,
        "linked": True,
    }]
    monkeypatch.setattr(desktop_commands, "channel_statuses", lambda: rows)
    client = await _open_test_client()
    try:
        response = await client.get("/channels", headers={"Authorization": "Bearer secret"})
        payload = await response.json()
        assert response.status == 200
        assert payload == {"ok": True, "channels": rows}
        assert "test-secret-value" not in json.dumps(payload)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_config_get_masks_secret_metadata(monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "bots:\n  tg_bot_token: configured-token\n  tg_allowed_users: ['1001']\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    client = await _open_test_client()
    try:
        response = await client.get(
            "/channels/telegram/config",
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()
        assert response.status == 200
        assert payload["ok"] is True
        assert payload["config"]["configured"] is True
        assert payload["config"]["source"] == str(config)
        assert "configured-token" not in json.dumps(payload)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_config_save_returns_status_and_restart_requirement(
    monkeypatch, tmp_path
):
    from zero_agent.frontends import desktop_commands

    config = tmp_path / "config.yaml"
    config.write_text("default_backend: default\nbots:\n  old_key: keep\n", encoding="utf-8")
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    rows = [{
        "id": "telegram",
        "running": True,
        "configured": True,
    }]
    monkeypatch.setattr(desktop_commands, "channel_statuses", lambda: rows)
    client = await _open_test_client()
    try:
        response = await client.post(
            "/channels/telegram/config",
            json={
                "values": {
                    "tg_bot_token": "new-token",
                    "tg_allowed_users": ["1001"],
                },
            },
            headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()
        assert response.status == 200
        assert payload["ok"] is True
        assert payload["channels"] == rows
        assert payload["requiresRestart"] is True
        assert "new-token" not in json.dumps(payload)
        assert "tg_bot_token: new-token" in config.read_text(encoding="utf-8")
        assert "tg_allowed_users:" in config.read_text(encoding="utf-8")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_config_rejects_invalid_fields_and_environment_overrides(
    monkeypatch, tmp_path
):
    config = tmp_path / "config.yaml"
    config.write_text("bots: {}\n", encoding="utf-8")
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    client = await _open_test_client()
    try:
        headers = {"Authorization": "Bearer secret"}
        unknown = await client.post(
            "/channels/telegram/config",
            json={"values": {"unknown": "value"}},
            headers=headers,
        )
        scalar = await client.post(
            "/channels/telegram/config",
            json={"values": {"tg_allowed_users": "1001"}},
            headers=headers,
        )
        monkeypatch.setenv("TG_BOT_TOKEN", "environment-token")
        environment = await client.post(
            "/channels/telegram/config",
            json={"values": {"tg_bot_token": "file-token"}},
            headers=headers,
        )
        assert unknown.status == 400
        assert scalar.status == 400
        assert environment.status == 409
        assert "file-token" not in await environment.text()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_config_unknown_id_and_missing_token_are_rejected():
    client = await _open_test_client()
    try:
        headers = {"Authorization": "Bearer secret"}
        unknown_get = await client.get("/channels/unknown/config", headers=headers)
        unknown_post = await client.post(
            "/channels/unknown/config",
            json={"values": {}},
            headers=headers,
        )
        missing_token = await client.get("/channels/telegram/config")
        assert unknown_get.status == 404
        assert unknown_post.status == 404
        assert missing_token.status == 401
    finally:
        await client.close()


def test_telegram_status_requires_allow_list(monkeypatch, tmp_path):
    from zero_agent.frontends import desktop_commands

    config = tmp_path / "config.yaml"
    config.write_text("bots:\n  tg_bot_token: token-only\n", encoding="utf-8")
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TG_ALLOWED_USERS", raising=False)
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    monkeypatch.setattr(desktop_commands, "running_services", lambda use_cache=False: {})
    row = next(item for item in desktop_commands.channel_statuses() if item["id"] == "telegram")

    assert row["configured"] is False
    assert row["requiredKeys"] == ["tg_bot_token", "tg_allowed_users"]



@pytest.mark.asyncio
async def test_wechat_login_routes_use_authenticated_manager(monkeypatch):
    from zero_agent.frontends import desktop_commands

    class FakeQrManager:
        def __init__(self):
            self.closed = False
            self.session = {
                "sessionId": "session-1",
                "status": "pending",
                "qrDataUrl": "data:image/png;base64,qr",
            }

        def start(self):
            return dict(self.session)

        def status(self, session_id):
            if session_id != "session-1":
                raise KeyError(session_id)
            return dict(self.session)

        def cancel(self, session_id):
            if session_id != "session-1":
                raise KeyError(session_id)
            self.session["status"] = "cancelled"
            return dict(self.session)

        def close(self):
            self.closed = True

    manager = FakeQrManager()
    monkeypatch.setattr(desktop_commands, "running_services", lambda use_cache=False: {})
    client = await _open_test_client(wechat_qr_manager=manager)
    try:
        headers = {"Authorization": "Bearer secret"}
        started = await client.post("/channels/wechat/login", headers=headers)
        started_session = dict(manager.session)
        status = await client.get("/channels/wechat/login/session-1", headers=headers)
        cancelled = await client.post(
            "/channels/wechat/login/session-1/cancel",
            headers=headers,
        )
        unknown = await client.get("/channels/wechat/login/missing", headers=headers)
        assert started.status == 200
        assert await started.json() == {"ok": True, **started_session}
        assert status.status == 200
        assert (await status.json())["status"] == "pending"
        assert cancelled.status == 200
        assert (await cancelled.json())["status"] == "cancelled"
        assert unknown.status == 404
        assert "bot_token" not in await started.text()
    finally:
        await client.close()
    assert manager.closed is True


@pytest.mark.asyncio
async def test_wechat_login_start_rejects_running_process_and_failed_initialization(
    monkeypatch,
):
    from zero_agent.frontends import desktop_commands

    class FailedQrManager:
        def start(self):
            return {
                "sessionId": "failed-1",
                "status": "failed",
                "error": "QR initialization failed",
            }

        def close(self):
            pass

    monkeypatch.setattr(
        desktop_commands,
        "running_services",
        lambda use_cache=False: {"bots/wechat_app.py": 4321},
    )
    client = await _open_test_client(wechat_qr_manager=FailedQrManager())
    try:
        blocked = await client.post(
            "/channels/wechat/login",
            headers={"Authorization": "Bearer secret"},
        )
        assert blocked.status == 409
    finally:
        await client.close()

    monkeypatch.setattr(desktop_commands, "running_services", lambda use_cache=False: {})
    client = await _open_test_client(wechat_qr_manager=FailedQrManager())
    try:
        failed = await client.post(
            "/channels/wechat/login",
            headers={"Authorization": "Bearer secret"},
        )
        assert failed.status == 503
        assert (await failed.json())["status"] == "failed"
    finally:
        await client.close()
@pytest.mark.asyncio
async def test_channel_link_endpoint_validates_id_and_boolean(monkeypatch, tmp_path):
    from zero_agent.frontends import desktop_commands

    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(tmp_path / "channels.json"))
    monkeypatch.setattr(
        desktop_commands,
        "channel_statuses",
        lambda: [{
            "id": "telegram",
            "label": "Telegram",
            "module": "bots/telegram_app.py",
            "source": "telegram",
            "configured": False,
            "requiredKeys": ["tg_bot_token"],
            "running": False,
            "pid": None,
            "linked": False,
        }],
    )
    client = await _open_test_client()
    try:
        headers = {"Authorization": "Bearer secret"}
        invalid = await client.post("/channels/telegram/link", json={"linked": "false"}, headers=headers)
        assert invalid.status == 400

        updated = await client.post("/channels/telegram/link", json={"linked": False}, headers=headers)
        assert updated.status == 200
        assert json.loads((tmp_path / "channels.json").read_text(encoding="utf-8")) == {
            "telegram": {"linked": False},
        }

        unknown = await client.post("/channels/nope/link", json={"linked": False}, headers=headers)
        assert unknown.status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_lifecycle_endpoints_delegate_and_return_snapshot(monkeypatch):
    from zero_agent.frontends import desktop_commands

    snapshot = [{"id": "telegram", "running": False, "linked": True}]
    calls = []
    monkeypatch.setattr(desktop_commands, "channel_statuses", lambda: snapshot)
    monkeypatch.setattr(
        desktop_commands,
        "start_channel",
        lambda channel_id: calls.append(("start", channel_id)) or (True, "Started"),
    )
    monkeypatch.setattr(
        desktop_commands,
        "stop_channel",
        lambda channel_id: calls.append(("stop", channel_id)) or (True, "Stopped"),
    )
    client = await _open_test_client()
    try:
        headers = {"Authorization": "Bearer secret"}
        started = await client.post("/channels/telegram/start", headers=headers)
        stopped = await client.post("/channels/telegram/stop", headers=headers)

        assert started.status == 200
        assert await started.json() == {"ok": True, "message": "Started", "channels": snapshot}
        assert stopped.status == 200
        assert await stopped.json() == {"ok": True, "message": "Stopped", "channels": snapshot}
        assert calls == [("start", "telegram"), ("stop", "telegram")]
    finally:
        await client.close()

def test_load_bridge_security_generates_token_when_absent(monkeypatch) -> None:
    monkeypatch.delenv("ZA_DESKTOP_BRIDGE_TOKEN", raising=False)
    monkeypatch.setenv("ZA_DESKTOP_BRIDGE_ALLOWED_ORIGINS", "https://desktop.example/")
    monkeypatch.delenv("ZA_DESKTOP_BRIDGE_ALLOW_REMOTE", raising=False)
    monkeypatch.setattr(desktop_bridge.secrets, "token_urlsafe", lambda size: f"generated-{size}")

    security = desktop_bridge.load_bridge_security("127.0.0.1", 14168)

    assert security.token == "generated-32"
    assert security.token_explicit is False
    assert "http://127.0.0.1:14168" in security.allowed_origins
    assert "http://localhost:14168" in security.allowed_origins
    assert "https://desktop.example" in security.allowed_origins


def test_desktop_bridge_detects_orphaned_desktop_process() -> None:
    root = Path(__file__).resolve().parents[1]
    tauri_source = (
        root / "zero_agent" / "frontends" / "desktop" / "src-tauri" / "src" / "lib.rs"
    ).read_text(encoding="utf-8")

    assert desktop_bridge.desktop_parent_is_alive(123, current_parent_pid=123)
    assert not desktop_bridge.desktop_parent_is_alive(123, current_parent_pid=1)
    assert '.env("ZA_DESKTOP_PARENT_PID", std::process::id().to_string())' in tauri_source


def test_desktop_bridge_parent_monitor_stops_after_reparent(monkeypatch) -> None:
    parent_pid_samples = iter((123, 1))
    signals: list[tuple[int, int]] = []

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(desktop_bridge.os, "getppid", lambda: next(parent_pid_samples))
    monkeypatch.setattr(desktop_bridge.asyncio, "sleep", no_wait)
    monkeypatch.setattr(desktop_bridge.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(desktop_bridge.os, "getpid", lambda: 456)

    asyncio.run(desktop_bridge.monitor_desktop_parent(123))

    assert signals == [(456, desktop_bridge.signal.SIGTERM)]


def test_desktop_bridge_parent_monitor_uses_windows_process_handle(monkeypatch) -> None:
    parent_states = iter((True, False))
    closed_handles: list[object] = []
    signals: list[tuple[int, int]] = []

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(desktop_bridge.os, "name", "nt")
    monkeypatch.setattr(desktop_bridge, "_windows_parent_handle", lambda _pid: "handle")
    monkeypatch.setattr(
        desktop_bridge,
        "_windows_parent_is_alive",
        lambda _handle: next(parent_states),
    )
    monkeypatch.setattr(
        desktop_bridge,
        "_close_windows_parent_handle",
        lambda handle: closed_handles.append(handle),
    )
    monkeypatch.setattr(desktop_bridge.asyncio, "sleep", no_wait)
    monkeypatch.setattr(desktop_bridge.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(desktop_bridge.os, "getpid", lambda: 456)

    asyncio.run(desktop_bridge.monitor_desktop_parent(123))

    assert closed_handles == ["handle"]
    assert signals == [(456, desktop_bridge.signal.SIGTERM)]


def test_load_bridge_security_remote_host_requires_allow_flag_and_explicit_token(monkeypatch) -> None:
    monkeypatch.delenv("ZA_DESKTOP_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("ZA_DESKTOP_BRIDGE_ALLOW_REMOTE", raising=False)

    with pytest.raises(ValueError):
        desktop_bridge.load_bridge_security("0.0.0.0", 14168)

    monkeypatch.setenv("ZA_DESKTOP_BRIDGE_ALLOW_REMOTE", "1")
    with pytest.raises(ValueError):
        desktop_bridge.load_bridge_security("0.0.0.0", 14168)

    monkeypatch.setenv("ZA_DESKTOP_BRIDGE_TOKEN", "explicit-token")
    security = desktop_bridge.load_bridge_security("0.0.0.0", 14168)

    assert security.allow_remote is True
    assert security.token == "explicit-token"
    assert security.token_explicit is True


def test_desktop_bridge_public_status_is_constrained_and_anonymous() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            async with client.get("/status") as resp:
                payload = await resp.json()
                assert resp.status == 200
                assert set(payload) == {"ok", "running", "ready", "authRequired"}
                assert payload == {"ok": True, "running": True, "ready": True, "authRequired": True}
            async with client.get("/") as resp:
                assert resp.status == 200
        finally:
            await client.close()

    asyncio.run(run())


def test_desktop_bridge_api_requires_token() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            async with client.get("/config") as resp:
                assert resp.status == 401
            async with client.get("/config", headers={"Authorization": "Bearer wrong"}) as resp:
                assert resp.status == 401
            async with client.get(
                "/config",
                headers={"Authorization": "Bearer wrong", "X-ZA-Desktop-Token": "secret"},
            ) as resp:
                assert resp.status == 200
            async with client.get("/session/sess-test/file?path=report.pdf") as resp:
                assert resp.status == 401
            async with client.get(
                "/session/sess-test/file?path=report.pdf&token=secret"
            ) as resp:
                assert resp.status == 404
        finally:
            await client.close()

    asyncio.run(run())


def test_desktop_bridge_origin_is_checked_before_token() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            async with client.get(
                "/config",
                headers={"Origin": "http://evil.invalid", "Authorization": "Bearer secret"},
            ) as resp:
                assert resp.status == 403
                assert "Access-Control-Allow-Origin" not in resp.headers
        finally:
            await client.close()

    asyncio.run(run())


def test_desktop_bridge_allows_token_and_exact_origin_cors() -> None:
    origin = "http://127.0.0.1:14168"

    async def run() -> None:
        client = await _open_test_client(_bridge_security(origin=origin))
        try:
            async with client.get(
                "/config",
                headers={"Origin": origin, "Authorization": "Bearer secret"},
            ) as resp:
                payload = await resp.json()
                assert resp.status == 200
                assert payload["workspaceDir"]
                assert resp.headers["Access-Control-Allow-Origin"] == origin
                assert resp.headers["Access-Control-Allow-Origin"] != "*"
            async with client.get(
                "/sessions",
                headers={"Origin": origin, "X-ZA-Desktop-Token": "secret"},
            ) as resp:
                payload = await resp.json()
                assert resp.status == 200
                assert "sessions" in payload
                assert resp.headers["Access-Control-Allow-Origin"] == origin
        finally:
            await client.close()

    asyncio.run(run())


def test_desktop_bridge_options_returns_allowed_cors() -> None:
    origin = "http://127.0.0.1:14168"

    async def run() -> None:
        client = await _open_test_client(_bridge_security(origin=origin))
        try:
            async with client.options(
                "/config",
                headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
            ) as resp:
                assert resp.status == 204
                assert resp.headers["Access-Control-Allow-Origin"] == origin
                assert resp.headers["Access-Control-Allow-Origin"] != "*"
                assert "Authorization" in resp.headers["Access-Control-Allow-Headers"]
                assert "X-ZA-Desktop-Token" in resp.headers["Access-Control-Allow-Headers"]
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_session_file_handler_serves_only_files_inside_session_cwd(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    output = workspace / "reports" / "summary.pdf"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"pdf")
    outside = tmp_path / "private.txt"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(
        desktop_bridge,
        "manager",
        SimpleNamespace(
            lock=threading.RLock(),
            sessions={"sess-test": SimpleNamespace(cwd=str(workspace))},
            workspace_dir=str(workspace),
        ),
    )

    response = await desktop_bridge.session_file_handler(SimpleNamespace(
        match_info={"sid": "sess-test"},
        query={"path": "reports/summary.pdf"},
    ))

    assert Path(response._path) == output
    assert response.headers["Content-Disposition"].endswith("summary.pdf")
    with pytest.raises(web.HTTPNotFound):
        await desktop_bridge.session_file_handler(SimpleNamespace(
            match_info={"sid": "sess-test"},
            query={"path": str(outside)},
        ))


@pytest.mark.asyncio
async def test_session_image_handler_serves_preview_from_session_cwd(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    image = workspace / "plan" / "diagram.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"png")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"private")
    monkeypatch.setattr(
        desktop_bridge,
        "manager",
        SimpleNamespace(
            lock=threading.RLock(),
            sessions={"sess-test": SimpleNamespace(cwd=str(workspace))},
            workspace_dir=str(workspace),
        ),
    )

    response = await desktop_bridge.session_image_handler(SimpleNamespace(
        match_info={"sid": "sess-test"},
        query={"path": str(image)},
    ))

    assert Path(response._path) == image
    assert response.headers["Content-Type"] == "image/png"
    with pytest.raises(web.HTTPNotFound):
        await desktop_bridge.session_image_handler(SimpleNamespace(
            match_info={"sid": "sess-test"},
            query={"path": str(outside)},
        ))


def test_normalize_prompt_returns_saved_paths_for_native_attachments() -> None:
    data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    prompt, image_ids, image_paths = desktop_bridge.normalize_prompt(
        "what is this?",
        [{"id": "img-test", "dataUrl": data_url}],
    )

    assert image_ids == ["img-test"]
    assert len(image_paths) == 1
    assert Path(image_paths[0]).is_file()
    assert f"[image:{image_paths[0]}]" in prompt


def test_desktop_bridge_ws_requires_query_token_and_sends_bridge_ready() -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            with pytest.raises(WSServerHandshakeError) as exc:
                await client.ws_connect("/ws")
            assert exc.value.status == 401

            ws = await client.ws_connect("/ws?token=secret")
            try:
                payload = await ws.receive_json()
                assert payload["type"] == "bridge-ready"
                assert payload["http"] is True
                assert payload["wsEventsOnly"] is True
            finally:
                await ws.close()
        finally:
            await client.close()

    asyncio.run(run())

def test_web_bridge_and_tauri_share_desktop_static_frontend() -> None:
    root = Path(__file__).resolve().parents[1]
    bridge_source = inspect.getsource(desktop_bridge.create_app)
    tauri_conf = json.loads(
        (root / "zero_agent" / "frontends" / "desktop" / "src-tauri" / "tauri.conf.json")
        .read_text(encoding="utf-8")
    )

    assert 'APP_DIR / "desktop" / "static"' in bridge_source
    assert tauri_conf["build"]["frontendDist"] == "../static"


@pytest.mark.asyncio
async def test_frontend_root_busts_webview_cache_for_each_app_load() -> None:
    client = await _open_test_client()
    try:
        response = await client.get("/?za_ui=webview-test-123")
        body = await response.text()
        assert response.status == 200
        assert response.headers["Cache-Control"].startswith("no-store")
        assert 'styles.css?v=webview-test-123' in body
        assert 'app.js?v=webview-test-123' in body
        assert 'za-web.js?v=webview-test-123' in body
        assert 'vendor/katex/katex.min.css?v=webview-test-123' in body
        assert 'vendor/katex/katex.min.js?v=webview-test-123' in body
    finally:
        await client.close()


def test_tauri_launches_its_own_bridge_without_a_browser() -> None:
    root = Path(__file__).resolve().parents[1]
    tauri_source = (
        root / "zero_agent" / "frontends" / "desktop" / "src-tauri" / "src" / "lib.rs"
    ).read_text(encoding="utf-8")

    assert "fn stop_owned_bridge()" in tauri_source
    assert "stop_owned_bridge();" in tauri_source
    assert '.env("ZA_DESKTOP_BRIDGE_NO_BROWSER", "1")' in tauri_source
    assert "?za_ui=" in tauri_source


def test_desktop_bridge_resolves_zeroagent_mode_prompts() -> None:
    from zero_agent.frontends.desktop_commands import prompt_for

    prompt = prompt_for("/goal", "ship ZA desktop parity")

    assert prompt is not None
    assert "Goal 模式" in prompt
    assert "ship ZA desktop parity" in prompt


def test_desktop_bridge_resolves_init_prompt() -> None:
    from zero_agent.frontends.desktop_commands import PALETTE_ENTRIES, prompt_for

    init_entry = next(entry for entry in PALETTE_ENTRIES if entry[0] == "/init")
    prompt = prompt_for("/init", "browser only")

    assert "身份画像" in init_entry[2]
    assert prompt is not None
    assert "config.yaml" in prompt
    assert "memory/sops/web_setup_sop.md" in prompt
    assert "memory/sops/tmwebdriver_sop.md" in prompt
    assert "自由文本" in prompt
    assert "ask_user" in prompt
    assert "browser only" in prompt


def test_slash_palette_distinguishes_resume_and_continue() -> None:
    from zero_agent.frontends.desktop_commands import PALETTE_ENTRIES

    resume = next(entry for entry in PALETTE_ENTRIES if entry[0] == "/resume")
    response = asyncio.run(desktop_bridge.slash_commands_handler(None))
    payload = json.loads(response.text)
    commands = {entry["cmd"] for entry in payload["commands"]}

    assert "任意历史会话" in resume[2]
    assert "/resume" in commands
    assert "/scheduler" in commands
    assert "/continue" in commands
    assert next(entry for entry in payload["commands"] if entry["cmd"] == "/continue")["argHint"] == ""
    assert next(entry for entry in payload["commands"] if entry["cmd"] == "/continue")["description"] == "继续最近一个历史会话"


def test_resume_session_listing_defaults_to_ten(monkeypatch, tmp_path) -> None:
    configured_sessions_dir = tmp_path / "configured-sessions"
    seen_sessions_dirs = []

    class DummyContinue:
        @staticmethod
        def set_sessions_dir(path):
            seen_sessions_dirs.append(path)

        @staticmethod
        def list_sessions(exclude_pid=None):
            return [
                (str(tmp_path / f"session-{idx}.json"), 1000 + idx, f"preview {idx}", idx)
                for idx in range(12)
            ]

    manager = desktop_bridge.AgentManager()
    monkeypatch.setattr(manager, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(manager, "sessions_dir", str(configured_sessions_dir))
    monkeypatch.setattr(manager, "ensure_project_import_path", lambda: None)
    monkeypatch.setitem(__import__("sys").modules, "zero_agent.extensions.builtin.channels.shared.continue_cmd", DummyContinue)

    sessions = manager.list_resume_sessions()

    assert seen_sessions_dirs == [str(configured_sessions_dir)]
    assert len(sessions) == 10
    assert sessions[0]["index"] == 1
    assert sessions[-1]["index"] == 10


def test_resume_history_creates_runner_for_live_session(monkeypatch, tmp_path) -> None:
    class DummyContinue:
        @staticmethod
        def set_sessions_dir(_path):
            pass

        @staticmethod
        def list_sessions(exclude_pid=None):
            return [(str(tmp_path / "history.txt"), 1, "preview", 1)]

        @staticmethod
        def restore(runner, _path):
            assert runner == "runner"
            return "restored", True

        @staticmethod
        def extract_ui_messages(_path):
            return []

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    monkeypatch.setattr(manager, "make_agent", lambda _sess: "runner")
    monkeypatch.setattr(manager, "ensure_project_import_path", lambda: None)
    monkeypatch.setitem(__import__("sys").modules, "zero_agent.extensions.builtin.channels.shared.continue_cmd", DummyContinue)

    result = manager.resume_history(sess.id, 1)

    assert result["ok"] is True
    assert sess.agent == "runner"



def test_resume_history_replaces_existing_sqlite_messages(monkeypatch, tmp_path) -> None:
    class DummyRunner:
        def history_snapshot(self):
            return [{"role": "user", "content": "old"}]

        def replace_history(self, history):
            self.history = history

    class DummyContinue:
        @staticmethod
        def set_sessions_dir(_path):
            pass

        @staticmethod
        def list_sessions(exclude_pid=None):
            return [(str(tmp_path / "history.txt"), 1, "preview", 1)]

        @staticmethod
        def restore(runner, _path):
            return "restored", True

        @staticmethod
        def extract_ui_messages(_path):
            return [{"role": "user", "content": "new history"}]

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "old history")
    runner = DummyRunner()
    sess.agent = runner
    monkeypatch.setattr(manager, "ensure_project_import_path", lambda: None)
    monkeypatch.setitem(__import__("sys").modules, "zero_agent.extensions.builtin.channels.shared.continue_cmd", DummyContinue)

    result = manager.resume_history(sess.id, 1)

    assert result["ok"] is True
    assert [message["content"] for message in sess.messages] == ["new history", "restored"]
    restored = desktop_bridge.AgentManager()
    assert [message["content"] for message in restored.sessions[sess.id].messages] == [
        "new history",
        "restored",
    ]



def test_resume_history_removes_old_sqlite_messages_when_source_has_no_user(
    monkeypatch,
    tmp_path,
) -> None:
    class DummyRunner:
        def history_snapshot(self):
            return []

    class DummyContinue:
        @staticmethod
        def set_sessions_dir(_path):
            pass

        @staticmethod
        def list_sessions(exclude_pid=None):
            return [(str(tmp_path / "history.txt"), 1, "preview", 1)]

        @staticmethod
        def restore(runner, _path):
            return "summary only", False

        @staticmethod
        def extract_ui_messages(_path):
            return []

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "old history")
    sess.agent = DummyRunner()
    monkeypatch.setattr(manager, "ensure_project_import_path", lambda: None)
    monkeypatch.setitem(__import__("sys").modules, "zero_agent.extensions.builtin.channels.shared.continue_cmd", DummyContinue)

    manager.resume_history(sess.id, 1)

    assert manager.sessions[sess.id].messages[0]["content"] == "summary only"
    assert sess.id not in desktop_bridge.AgentManager().sessions
def test_legacy_session_keeps_pid_response_log(monkeypatch, tmp_path) -> None:
    class DummyAgent:
        client = type("Client", (), {"log_path": None})()

    captured = {}
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )},
        workspace_dir=str(tmp_path), memory_dir=str(tmp_path), sessions_dir=str(tmp_path / "sessions"),
    ))
    monkeypatch.setattr(desktop_bridge, "ZeroAgent", lambda **kwargs: captured.setdefault("agent", DummyAgent()))
    monkeypatch.setattr(desktop_bridge, "AgentRunner", lambda agent: agent)
    manager = desktop_bridge.AgentManager()
    sess = desktop_bridge.Session(id="legacy")

    manager.make_agent(sess)

    assert sess.log_path is None



def test_restarted_desktop_session_rehydrates_llm_history(monkeypatch, tmp_path) -> None:
    class DummyClient:
        history = []

    class DummyAgent:
        client = DummyClient()

    manager = desktop_bridge.AgentManager()
    sess = desktop_bridge._session_from_persisted({
        "id": "sess-123456789abc",
        "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answer"},
            {"role": "system", "content": "status"},
        ],
    }, str(tmp_path))
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m"
        )}, sessions_dir=str(tmp_path), workspace_dir=str(tmp_path), memory_dir=str(tmp_path),
    ))
    monkeypatch.setattr(desktop_bridge, "ZeroAgent", lambda **kwargs: DummyAgent())
    monkeypatch.setattr(desktop_bridge, "AgentRunner", lambda agent: agent)

    manager.make_agent(sess)

    assert DummyAgent.client.history == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
    ]

def _terminal(status: str, reason: str, text: str = "", data=None) -> dict:
    return {
        "type": "terminal",
        "status": status,
        "reason": reason,
        "text": text,
        "data": data,
        "turn": 1,
        "source": "agent",
        "certificate": None,
    }


def _run_terminal(status: str, reason: str, text: str = "", data=None):
    class TerminalRunner:
        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            out = queue.Queue()
            out.put(_terminal(status, reason, text, data))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.agent = TerminalRunner()
    manager.add_message(sess, "user", "hello")
    sess.status = "running"
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "partial",
        "partial": True,
    }
    manager.run_agent_turn(sess, "hello")
    return sess


def test_run_agent_turn_registers_and_updates_one_agent_snapshot() -> None:
    sess = _run_terminal("completed", "finished", "answer")

    assert len(sess.sub_agents) == 1
    agent = sess.sub_agents[0]
    assert re.fullmatch(r"agent-[0-9a-f]{12}", agent["id"])
    assert agent["name"] == "ZeroAgent"
    assert agent["type"] == "session-agent"
    assert agent["status"] == "completed"
    assert agent["reason"] == "finished"
    assert isinstance(agent["created_at"], float)
    assert isinstance(agent["updated_at"], float)


def test_restored_running_agent_is_cancelled_for_bridge_restart(tmp_path) -> None:
    sess = desktop_bridge._session_from_persisted(
        {
            "id": "sess-123456789abc",
            "messages": [{"role": "user", "content": "hello"}],
            "sub_agents": [{
                "id": "agent-aaaaaaaaaaaa",
                "name": "ZeroAgent",
                "type": "session-agent",
                "status": "running",
                "created_at": 1.0,
                "updated_at": 1.0,
                "reason": "",
            }],
        },
        str(tmp_path),
    )

    assert sess.sub_agents[0]["status"] == "cancelled"
    assert sess.sub_agents[0]["reason"] == "bridge_restarted"


def test_agent_get_and_cancel_use_defensive_snapshot_and_real_abort() -> None:
    class AbortableRunner:
        def __init__(self):
            self.aborted = False

        def abort(self):
            self.aborted = True

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    manager.add_message(sess, "user", "hello")
    runner = AbortableRunner()
    sess.agent = runner
    sess.agent_turn_token = "turn"
    sess.sub_agents = [{
        "id": "agent-aaaaaaaaaaaa",
        "name": "ZeroAgent",
        "type": "session-agent",
        "status": "running",
        "created_at": 1.0,
        "updated_at": 1.0,
        "reason": "",
    }]

    agents = manager.get_agents(sess.id)
    agents[0]["status"] = "failed"
    assert sess.sub_agents[0]["status"] == "running"
    result = manager.cancel_agent(sess.id, "agent-aaaaaaaaaaaa")

    assert runner.aborted is True
    assert result["agents"][0]["status"] == "cancelled"
    assert result["agents"][0]["reason"] == "user_cancelled"
    with pytest.raises(web.HTTPNotFound):
        manager.cancel_agent(sess.id, "agent-bbbbbbbbbbbb")


def test_desktop_subagent_cancel_queues_request_for_owning_worker(tmp_path, monkeypatch) -> None:
    from zero_agent.utils.subagent_registry import take_subagent_cancel

    manager = desktop_bridge.AgentManager()
    monkeypatch.setattr(manager, "sessions_dir", str(tmp_path))
    sess = manager.create_session(cwd=manager.workspace_dir)
    agent_id = "subagent-" + "a" * 32
    sess.sub_agents = [{
        "id": agent_id, "type": "subagent", "status": "running",
        "pid": 4242, "detached": True, "cancel_supported": True,
    }]

    def disallow_pid_lookup(*_args):
        pytest.fail("Desktop must not use a registry PID")

    with monkeypatch.context() as signals:
        signals.setattr(os, "kill", disallow_pid_lookup)
        if hasattr(os, "killpg"):
            signals.setattr(os, "killpg", disallow_pid_lookup)
        result = manager.cancel_agent(sess.id, agent_id)

    assert result["agents"][0]["status"] == "running"
    assert result["agents"][0]["reason"] == "cancellation_requested"
    assert take_subagent_cancel(manager._subagent_registry_path(sess), agent_id)


def test_desktop_registries_have_separate_writable_parents(tmp_path, monkeypatch):
    manager = desktop_bridge.AgentManager()
    monkeypatch.setattr(manager, "sessions_dir", str(tmp_path))
    first = manager.create_session(cwd=manager.workspace_dir)
    second = manager.create_session(cwd=manager.workspace_dir)

    first_registry = Path(manager._subagent_registry_path(first))
    second_registry = Path(manager._subagent_registry_path(second))
    assert first_registry.parent != second_registry.parent
    assert first_registry.parent.parent == second_registry.parent.parent


@pytest.mark.skipif(os.name != "posix", reason="POSIX lease probe in the owning process")
def test_desktop_reconciles_dead_subagent_owner_without_a_terminal_event(tmp_path, monkeypatch):
    from zero_agent.utils.subagent_registry import append_subagent_event, worker_owner_lease

    manager = desktop_bridge.AgentManager()
    monkeypatch.setattr(manager, "sessions_dir", str(tmp_path))
    sess = manager.create_session(cwd=manager.workspace_dir)
    registry = manager._subagent_registry_path(sess)
    agent_id = "subagent-" + "a" * 32

    lease = worker_owner_lease(registry, agent_id)
    try:
        assert append_subagent_event(registry, {
            "id": agent_id, "type": "subagent", "status": "running",
            "cancel_supported": True, "pid": 999999, "updated_at": 1,
        })
        manager._poll_subagent_registry(sess)
        assert next(a for a in manager.get_agents(sess.id) if a["id"] == agent_id)["status"] == "running"
    finally:
        lease.close()

    manager._poll_subagent_registry(sess)
    record = next(a for a in manager.get_agents(sess.id) if a["id"] == agent_id)
    assert record["status"] == "failed"
    assert record["reason"] == "worker_owner_exited"
    assert record["terminal"] is True


def test_run_agent_turn_keeps_cumulative_partial_once() -> None:
    class DummyRunner:
        def __init__(self):
            self.prompts = []

        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            self.prompts.append((prompt, images))
            self.prompt_capabilities = prompt_capabilities
            out = queue.Queue()
            out.put({"type": "chunk", "text": "Hel", "source": "agent", "turn": 1})
            out.put({"type": "chunk", "text": "Hello", "source": "agent", "turn": 1})
            out.put(_terminal("completed", "completion_certificate", "Hello"))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    runner = DummyRunner()
    sess.agent = runner
    manager.add_message(sess, "user", "hello")
    sess.status = "running"
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "",
        "partial": True,
    }

    manager.run_agent_turn(sess, "hello")

    assert len(runner.prompts) == 1
    assert runner.prompts[0][0] == "hello"
    assert runner.prompt_capabilities == ("file_delivery",)
    assert runner.prompts[0][1] == []
    assert sess.status == "idle"
    assert sess.partial is None
    assert sess.messages[-1]["role"] == "assistant"
    assert sess.messages[-1]["content"] == "Hello"
    assert "HelHello" not in sess.messages[-1]["content"]


def test_run_agent_turn_forwards_image_paths_to_runner() -> None:
    class DummyRunner:
        def __init__(self):
            self.images = None

        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            self.images = images
            out = queue.Queue()
            out.put(_terminal("completed", "completion_certificate", "done"))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    runner = DummyRunner()
    sess.agent = runner
    sess.status = "running"

    manager.run_agent_turn(sess, "look [image:/tmp/a.png]", ["/tmp/a.png"])

    assert runner.images == ["/tmp/a.png"]


def test_run_agent_turn_refreshes_token_usage() -> None:
    class FakeConfig:
        context_window = 12345

    class FakeClient:
        config = FakeConfig()
        _context_window = 12345
        system = "system prompt"
        history = [{"role": "user", "content": "hello"}]
        usage_stats = {
            "total_input_tokens": 111,
            "total_output_tokens": 22,
        }

    class FakeAgent:
        client = FakeClient()

    class TokenRunner:
        _agent = FakeAgent()

        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            out = queue.Queue()
            out.put({"type": "chunk", "text": "Hello", "source": "agent", "turn": 1})
            out.put(_terminal("completed", "completion_certificate", "Hello"))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.agent = TokenRunner()
    manager.add_message(sess, "user", "hello")
    sess.status = "running"
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "",
        "partial": True,
    }

    manager.run_agent_turn(sess, "hello")

    assert sess.token_usage["input"] == 111
    assert sess.token_usage["output"] == 22
    assert sess.token_usage["total"] > 0
    assert sess.token_usage["limit"] == 12345

def test_run_agent_turn_preserves_incremental_runner_chunks() -> None:
    class IncrementalRunner:
        inc_out = True

        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            out = queue.Queue()
            out.put({"type": "chunk", "text": "Hel", "source": "agent", "turn": 1})
            out.put({"type": "chunk", "text": "lo", "source": "agent", "turn": 1})
            out.put(_terminal("completed", "completion_certificate", "Hello"))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.agent = IncrementalRunner()
    manager.add_message(sess, "user", "hello")
    sess.status = "running"
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "",
        "partial": True,
    }

    manager.run_agent_turn(sess, "hello")

    assert sess.status == "idle"
    assert sess.partial is None
    assert sess.messages[-1]["content"] == "Hello"


def test_run_agent_turn_waiting_adds_input_required_message() -> None:
    data = {
        "status": "INTERRUPT",
        "intent": "HUMAN_INTERVENTION",
        "data": {"question": "Continue?", "candidates": ["yes", "no"]},
    }

    sess = _run_terminal("waiting", "human_intervention", data=data)

    assert sess.status == "waiting"
    assert sess.terminal_status == "waiting"
    assert sess.terminal_reason == "human_intervention"
    assert sess.partial is None
    message = sess.messages[-1]
    assert message["role"] == "system"
    assert message["content"] == "Continue?"
    assert message["kind"] == "input_required"
    assert message["candidates"] == ["yes", "no"]


def test_run_agent_turn_budget_exhausted_is_error_with_reason() -> None:
    sess = _run_terminal("budget_exhausted", "max_turns", "Task did not complete")

    assert sess.status == "error"
    assert sess.last_error == "max_turns"
    assert sess.terminal_status == "budget_exhausted"
    assert sess.terminal_reason == "max_turns"
    assert sess.messages[-1]["role"] == "error"


def test_run_agent_turn_failed_is_error_with_reason() -> None:
    sess = _run_terminal("failed", "RuntimeError", "Operation failed")

    assert sess.status == "error"
    assert sess.last_error == "RuntimeError"
    assert sess.terminal_status == "failed"
    assert sess.terminal_reason == "RuntimeError"

def test_run_agent_turn_failed_persists_underlying_error_detail() -> None:
    sess = _run_terminal(
        "failed",
        "LLMError",
        "partial response",
        data={"error": "LLM 调用失败 [deepseek-flash]: timeout"},
    )

    assert sess.status == "error"
    assert sess.last_error == "LLM 调用失败 [deepseek-flash]: timeout"
    assert sess.terminal_reason == "LLMError"

def test_run_agent_turn_protocol_error_is_error_with_reason() -> None:
    sess = _run_terminal("protocol_error", "invalid_step_outcome", "Protocol error")

    assert sess.status == "error"
    assert sess.last_error == "invalid_step_outcome"
    assert sess.terminal_status == "protocol_error"


def test_run_agent_turn_cancelled_keeps_streamed_output() -> None:
    """热重启/取消中止回合时，用户已看到的流式输出必须留在转录里."""
    sess = _run_terminal("cancelled", "hot_restart", "partial answer")

    assert sess.status == "cancelled"
    assert sess.partial is None
    assert sess.terminal_status == "cancelled"
    assert sess.terminal_reason == "hot_restart"
    kept = [m for m in sess.messages if m["role"] == "assistant"]
    assert len(kept) == 1
    assert kept[0]["content"] == "partial"


def test_emit_session_state_includes_terminal_details(monkeypatch) -> None:
    emitted = []
    monkeypatch.setattr(desktop_bridge.hub, "emit", emitted.append)
    sess = desktop_bridge.Session(
        id="session-1",
        status="error",
        terminal_status="budget_exhausted",
        terminal_reason="max_turns",
    )

    desktop_bridge.emit_session_state(sess, "error")

    assert emitted[-1]["terminalStatus"] == "budget_exhausted"
    assert emitted[-1]["reason"] == "max_turns"


def test_cancel_marks_session_cancelled_and_aborts_runner() -> None:
    class AbortableRunner:
        def __init__(self):
            self.aborted = False

        def abort(self):
            self.aborted = True

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    runner = AbortableRunner()
    sess.agent = runner
    sess.status = "running"
    sess.partial = {"id": 1, "role": "assistant", "content": "", "partial": True}
    sess.pending_turns = [{"queue_id": "queued-1"}]

    result = manager.cancel(sess.id)

    assert result == {"ok": True, "sessionId": sess.id, "cancelledQueueIds": ["queued-1"]}
    assert runner.aborted is True
    assert sess.status == "cancelled"
    assert sess.partial is None
    assert sess.pending_turns == []
    assert sess.terminal_status == "cancelled"
    assert sess.terminal_reason == "user_cancelled"
def test_session_group_assignment_persists_and_reloads(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test",
            api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    first = desktop_bridge.AgentManager()
    session = first.create_session()
    first.add_message(session, "user", "hello")
    group = first.create_group("work")
    first.set_session_group(session.id, group["id"])

    second = desktop_bridge.AgentManager()
    assert second.sessions[session.id].group_id == group["id"]
def test_session_group_assignment_rolls_back_when_persistence_fails(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test",
            api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()
    group = manager.create_group("work")
    original_updated_at = session.updated_at

    def fail_persist(*, raise_on_error=False):
        raise OSError("read-only sessions store")

    monkeypatch.setattr(manager, "_persist_sessions", fail_persist)
    with pytest.raises(OSError, match="read-only"):
        manager.set_session_group(session.id, group["id"])

    assert session.group_id is None
    assert session.updated_at == original_updated_at


def test_session_groups_persist_empty_groups_and_delete_without_sessions(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test",
            api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()

    group = manager.create_group("工作")

    assert group["id"].startswith("group-")
    assert group["name"] == "工作"
    assert group["position"] == 0
    assert group["sessionIds"] == []
    reloaded = desktop_bridge.AgentManager()
    assert reloaded.list_groups() == [group]

    manager.set_session_group(session.id, group["id"])
    result = manager.delete_group(group["id"])

    assert result == {"ok": True, "groupId": group["id"], "sessionIds": [session.id]}
    assert session.id in manager.sessions
    assert manager.sessions[session.id].group_id is None
    assert manager.list_groups() == []


def test_create_group_rolls_back_memory_when_sqlite_write_fails(monkeypatch, tmp_path):
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()

    def fail_save(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(manager.session_store, "save_group", fail_save)

    with pytest.raises(OSError, match="database unavailable"):
        manager.create_group("work")

    assert manager.groups == {}




def test_deleted_group_state_remains_durable_after_later_persistence_failure(
    monkeypatch,
    tmp_path,
):
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()
    manager.add_message(session, "user", "hello")
    group = manager.create_group("work")
    manager.set_session_group(session.id, group["id"])
    manager.delete_group(group["id"])

    def fail_sync(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(manager.session_store, "sync_sessions", fail_sync)
    session.status = "running"

    with pytest.raises(OSError, match="database unavailable"):
        manager._persist_sessions()

    assert session.group_id is None
def test_session_group_assignment_rejects_unknown_group(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test",
            api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()

    with pytest.raises(web.HTTPNotFound):
        manager.set_session_group(session.id, "group-missing")

    assert session.group_id is None


def test_empty_sessions_are_not_persisted_until_first_user_message(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)
    manager = desktop_bridge.AgentManager()
    session = manager.create_session()

    db_path = tmp_path / "sessions" / "sessions.sqlite3"
    assert not manager.session_store.load_state()["sessions"]
    manager.add_message(session, "assistant", "answer without a user prompt")
    assert not manager.session_store.load_state()["sessions"]

    manager.add_message(session, "user", "  hello  ")
    state = manager.session_store.load_state()
    assert list(state["sessions"]) == [session.id]
    assert [message["content"] for message in state["sessions"][session.id]["messages"]] == [
        "answer without a user prompt",
        "  hello  ",
    ]
    assert db_path.exists()


def test_loading_legacy_json_sessions_is_ignored(monkeypatch, tmp_path) -> None:
    config = AgentConfig(
        llm_backends={"default": LLMBackendConfig(
            name="default", provider="openai", api_key="test", api_base="https://x", model="m",
        )},
        workspace_dir=str(tmp_path / "workspace"),
        memory_dir=str(tmp_path / "memory"),
        sessions_dir=str(tmp_path / "sessions"),
    )
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    legacy = sessions_dir / "sessions.json"
    legacy.write_text(json.dumps({
        "version": 1,
        "activeSessionId": "sess-legacy0000",
        "sessions": [
            {"id": "sess-legacy0000", "messages": [{"role": "user", "content": "legacy"}]},
        ],
    }), encoding="utf-8")
    before = legacy.read_bytes()
    monkeypatch.setattr(desktop_bridge, "load_default_config", lambda: config)

    manager = desktop_bridge.AgentManager()

    assert manager.sessions == {}
    assert legacy.read_bytes() == before


def test_session_plan_fields_default() -> None:
    sess = desktop_bridge.Session(id="sess-123456789abc")
    assert sess.plan_path is None
    assert sess.plan_status == "inactive"
    assert sess.plan_task == ""


def test_session_plan_fields_persist_round_trip(tmp_path) -> None:
    sess = desktop_bridge.Session(
        id="sess-123456789abc",
        plan_path="/tmp/plan.md",
        plan_status="ready",
        plan_task="build the thing",
    )
    payload = desktop_bridge._session_to_persistable(sess)
    assert payload["planPath"] == "/tmp/plan.md"
    assert payload["planStatus"] == "ready"
    assert payload["planTask"] == "build the thing"

    restored = desktop_bridge._session_from_persisted(payload, str(tmp_path))
    assert restored.plan_path == "/tmp/plan.md"
    assert restored.plan_status == "ready"
    assert restored.plan_task == "build the thing"


def test_session_plan_status_unknown_persisted_value_restores_inactive(tmp_path) -> None:
    restored = desktop_bridge._session_from_persisted(
        {"id": "sess-123456789abc", "planPath": "/tmp/plan.md", "planStatus": "bogus", "planTask": "x"},
        str(tmp_path),
    )
    assert restored.plan_status == "inactive"
    assert restored.plan_path == "/tmp/plan.md"
    assert restored.plan_task == "x"


def test_snapshot_exposes_plan_fields() -> None:
    manager = desktop_bridge.AgentManager()
    sess = desktop_bridge.Session(
        id="sess-123456789abc",
        plan_path="/tmp/plan.md",
        plan_status="ready",
        plan_task="build",
    )
    snap = manager.snapshot(sess)
    assert snap["planPath"] == "/tmp/plan.md"
    assert snap["planStatus"] == "ready"
    assert snap["planTask"] == "build"


def _completion_certificate(plan_remaining=0, verify_status="pass") -> dict:
    return {
        "task_id": "task-1",
        "status": "completed",
        "reason": "completion_certificate",
        "evidence_count": 1,
        "verify_status": verify_status,
        "plan_remaining": plan_remaining,
        "final_text": "plan complete",
    }


def _plan_terminal(status="completed", certificate=None) -> dict:
    return {
        "type": "terminal",
        "status": status,
        "reason": "completion_certificate" if status == "completed" else "RuntimeError",
        "text": "plan complete",
        "data": None,
        "turn": 1,
        "source": "agent",
        "certificate": certificate,
    }


def _plan_contract_runner(terminal: dict, mode=None):
    import types

    contract = types.SimpleNamespace(mode=mode)
    handler = types.SimpleNamespace(task_contract=contract)
    agent = types.SimpleNamespace(handler=handler)

    class PlanRunner:
        def __init__(self, agent):
            self._agent = agent

        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            out = queue.Queue()
            out.put(terminal)
            return out

    return PlanRunner(agent)


def _run_plan_turn(terminal: dict, mode=None, *, plan_path="/tmp/plan.md", plan_status="planning"):
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.agent = _plan_contract_runner(terminal, mode=mode)
    sess.plan_status = plan_status
    sess.plan_path = plan_path
    manager.add_message(sess, "user", "make a plan")
    sess.status = "running"
    sess.partial = {"id": sess.msg_seq + 1, "role": "assistant", "content": "", "partial": True}
    manager.run_agent_turn(sess, "make a plan")
    return sess


def test_run_agent_turn_plan_completion_sets_ready() -> None:
    sess = _run_plan_turn(
        _plan_terminal(certificate=_completion_certificate()),
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "ready"
    assert sess.status == "idle"


def test_run_agent_turn_plan_completed_without_certificate_not_ready() -> None:
    sess = _run_plan_turn(
        _plan_terminal(certificate=None),
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "planning"
    assert sess.status == "idle"


def test_run_agent_turn_plan_completed_with_remaining_items_not_ready() -> None:
    sess = _run_plan_turn(
        _plan_terminal(certificate=_completion_certificate(plan_remaining=1)),
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "planning"


def test_run_agent_turn_plan_completed_with_failed_verification_not_ready() -> None:
    sess = _run_plan_turn(
        _plan_terminal(certificate=_completion_certificate(verify_status="fail")),
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "planning"


def test_run_agent_turn_plan_failed_preserves_path() -> None:
    sess = _run_plan_turn(
        _plan_terminal(status="failed"),
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "failed"
    assert sess.plan_path == "/tmp/plan.md"


def test_run_agent_turn_plan_cancelled_preserves_path() -> None:
    terminal = dict(_plan_terminal(status="cancelled"))
    terminal["reason"] = "user_cancelled"
    sess = _run_plan_turn(
        terminal,
        mode=desktop_bridge.TaskMode.PLAN,
    )
    assert sess.plan_status == "cancelled"
    assert sess.plan_path == "/tmp/plan.md"


def test_run_agent_turn_open_failure_does_not_cancel_ready_plan() -> None:
    sess = _run_plan_turn(
        _plan_terminal(status="failed"),
        mode=desktop_bridge.TaskMode.OPEN,
        plan_status="ready",
    )

    assert sess.plan_status == "ready"
    assert sess.plan_path == "/tmp/plan.md"


def test_run_agent_turn_open_cancelled_does_not_cancel_ready_plan() -> None:
    terminal = dict(_plan_terminal(status="cancelled"))
    terminal["reason"] = "user_cancelled"
    sess = _run_plan_turn(
        terminal,
        mode=desktop_bridge.TaskMode.OPEN,
        plan_status="ready",
    )

    assert sess.plan_status == "ready"
    assert sess.plan_path == "/tmp/plan.md"


def test_start_plan_creates_workspace_and_submits_plan(monkeypatch) -> None:
    captured = {}

    class FakeRunner:
        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            captured["prompt"] = prompt
            captured["task_mode"] = task_mode
            captured["plan_path"] = plan_path
            out = queue.Queue()
            out.put(_plan_terminal(certificate=None))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    monkeypatch.setattr(manager, "make_agent", lambda s: FakeRunner())

    result = manager.start_plan(sess.id, "Build the thing")
    sess.thread.join(timeout=5)

    assert result["planTask"] == "Build the thing"
    assert captured["task_mode"] == desktop_bridge.TaskMode.PLAN
    assert captured["plan_path"] == result["planPath"]
    assert Path(result["planPath"]).is_file()
    assert sess.plan_status == "planning"
    assert sess.plan_task == "Build the thing"
    assert sess.plan_path == result["planPath"]


def test_start_plan_rejects_empty_task(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    with pytest.raises(web.HTTPBadRequest):
        manager.start_plan(sess.id, "   ")
    workspace = Path(manager.workspace_dir)
    assert [p for p in workspace.iterdir() if p.name.startswith("plan_")] == []


def test_start_plan_rejects_running_session(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.status = "running"
    with pytest.raises(web.HTTPConflict):
        manager.start_plan(sess.id, "task")


def test_start_plan_rejects_active_plan(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.plan_status = "ready"
    sess.plan_path = "/tmp/active-plan.md"
    sess.plan_task = "existing task"

    with pytest.raises(web.HTTPConflict) as exc_info:
        manager.start_plan(sess.id, "another task")

    payload = json.loads(exc_info.value.text)
    assert payload["planPath"] == "/tmp/active-plan.md"
    assert payload["planStatus"] == "ready"
    assert payload["planTask"] == "existing task"


def test_start_plan_rolls_back_on_submission_failure(monkeypatch) -> None:
    class RaisingRunner:
        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            raise RuntimeError("boom")

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    monkeypatch.setattr(manager, "make_agent", lambda s: RaisingRunner())
    workspace = Path(manager.workspace_dir)
    before = sorted(p.name for p in workspace.iterdir())

    with pytest.raises(RuntimeError):
        manager.start_plan(sess.id, "do the thing")

    after = sorted(p.name for p in workspace.iterdir())
    assert after == before
    assert sess.plan_path is None
    assert sess.plan_status == "inactive"
    assert sess.plan_task == ""


def test_execute_plan_requires_ready(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    with pytest.raises(web.HTTPConflict):
        manager.execute_plan(sess.id)


def test_execute_plan_requires_plan_file(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    sess.plan_status = "ready"
    sess.plan_path = "/nonexistent/plan.md"
    with pytest.raises(web.HTTPConflict):
        manager.execute_plan(sess.id)


def test_execute_plan_rolls_back_to_ready_on_failure(monkeypatch) -> None:
    class RaisingRunner:
        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            raise RuntimeError("boom")

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    plan_file = Path(manager.workspace_dir) / "plan.md"
    plan_file.write_text("- [x] task", encoding="utf-8")
    sess.plan_status = "ready"
    sess.plan_path = str(plan_file)
    sess.plan_task = "do it"
    monkeypatch.setattr(manager, "make_agent", lambda s: RaisingRunner())

    with pytest.raises(RuntimeError):
        manager.execute_plan(sess.id)

    assert sess.plan_status == "ready"


def test_execute_plan_submits_executing_task(monkeypatch) -> None:
    captured = {}

    class FakeRunner:
        def put_task(self, prompt, images=None, task_mode=None, plan_path=None, prompt_capabilities=None):
            captured["prompt"] = prompt
            captured["task_mode"] = task_mode
            captured["plan_path"] = plan_path
            captured["prompt_capabilities"] = prompt_capabilities
            out = queue.Queue()
            out.put(_plan_terminal(certificate=None))
            return out

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    plan_file = Path(manager.workspace_dir) / "plan.md"
    plan_file.write_text("- [x] task", encoding="utf-8")
    sess.plan_status = "ready"
    sess.plan_path = str(plan_file)
    sess.plan_task = "do it"
    monkeypatch.setattr(manager, "make_agent", lambda s: FakeRunner())

    result = manager.execute_plan(sess.id)
    sess.thread.join(timeout=5)

    assert result["planPath"] == str(plan_file)
    assert captured["task_mode"] == desktop_bridge.TaskMode.EXECUTING
    assert captured["plan_path"] == str(plan_file)
    assert captured["prompt_capabilities"] == ("file_delivery",)
    assert captured["prompt"] == "do it"
    assert sess.plan_status == "executing"


class _FakePlanManager:
    """Fake manager for plan HTTP handlers; never touches a real LLM runner."""

    def __init__(self) -> None:
        self.start_calls: list[tuple[str, str]] = []
        self.execute_calls: list[str] = []
        self.start_error: Exception | None = None
        self.execute_error: Exception | None = None
        self.start_result: dict = {"ok": True, "sessionId": "sess-123456789abc", "planPath": "/tmp/plan.md", "accepted": True}
        self.execute_result: dict = {"ok": True, "sessionId": "sess-123456789abc", "accepted": True}

    def start_plan(self, sid: str, task: str) -> dict:
        self.start_calls.append((sid, task))
        if self.start_error is not None:
            raise self.start_error
        return self.start_result

    def execute_plan(self, sid: str) -> dict:
        self.execute_calls.append(sid)
        if self.execute_error is not None:
            raise self.execute_error
        return self.execute_result


def _plan_client_run(test_fn) -> None:
    async def run() -> None:
        client = await _open_test_client()
        try:
            await test_fn(client)
        finally:
            await client.close()

    asyncio.run(run())


def test_plan_http_endpoint_starts_plan(monkeypatch) -> None:
    fake = _FakePlanManager()
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        headers = {"Authorization": "Bearer secret"}
        resp = await client.post("/session/sess-123456789abc/plan", json={"task": "build it"}, headers=headers)
        payload = await resp.json()
        assert resp.status == 202
        assert payload["ok"] is True
        assert fake.start_calls == [("sess-123456789abc", "build it")]

    _plan_client_run(run)


def test_plan_http_endpoint_rejects_empty_task(monkeypatch) -> None:
    fake = _FakePlanManager()
    fake.start_error = web.HTTPBadRequest(text=json.dumps({"error": "task is required"}), content_type="application/json")
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post(
            "/session/sess-123456789abc/plan", json={"task": "   "}, headers={"Authorization": "Bearer secret"}
        )
        assert resp.status == 400
        assert fake.start_calls == [("sess-123456789abc", "   ")]

    _plan_client_run(run)


def test_plan_http_endpoint_rejects_running_session(monkeypatch) -> None:
    fake = _FakePlanManager()
    fake.start_error = web.HTTPConflict(text=json.dumps({"error": "session is already running"}), content_type="application/json")
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post(
            "/session/sess-123456789abc/plan", json={"task": "build it"}, headers={"Authorization": "Bearer secret"}
        )
        assert resp.status == 409

    _plan_client_run(run)


def test_plan_http_endpoint_missing_session(monkeypatch) -> None:
    fake = _FakePlanManager()
    fake.start_error = web.HTTPNotFound(text=json.dumps({"error": "session not found: sess-123456789abc"}), content_type="application/json")
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post(
            "/session/sess-123456789abc/plan", json={"task": "build it"}, headers={"Authorization": "Bearer secret"}
        )
        assert resp.status == 404

    _plan_client_run(run)


def test_plan_execute_http_endpoint_requires_ready(monkeypatch) -> None:
    fake = _FakePlanManager()
    fake.execute_error = web.HTTPConflict(text=json.dumps({"error": "plan is not ready"}), content_type="application/json")
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post("/session/sess-123456789abc/plan/execute", headers={"Authorization": "Bearer secret"})
        assert resp.status == 409
        assert fake.execute_calls == ["sess-123456789abc"]

    _plan_client_run(run)


def test_plan_execute_http_endpoint_requires_plan_file(monkeypatch) -> None:
    fake = _FakePlanManager()
    fake.execute_error = web.HTTPConflict(text=json.dumps({"error": "plan file is missing"}), content_type="application/json")
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post("/session/sess-123456789abc/plan/execute", headers={"Authorization": "Bearer secret"})
        assert resp.status == 409

    _plan_client_run(run)


def test_plan_execute_http_endpoint_succeeds(monkeypatch) -> None:
    fake = _FakePlanManager()
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        resp = await client.post("/session/sess-123456789abc/plan/execute", headers={"Authorization": "Bearer secret"})
        payload = await resp.json()
        assert resp.status == 202
        assert payload["ok"] is True
        assert fake.execute_calls == ["sess-123456789abc"]

    _plan_client_run(run)


def test_agent_http_endpoints_delegate_snapshot_and_cancel(monkeypatch) -> None:
    class FakeAgentManager:
        def __init__(self) -> None:
            self.get_calls = []
            self.cancel_calls = []

        def get_agents(self, sid: str) -> list[dict]:
            self.get_calls.append(sid)
            return [{"id": "agent-aaaaaaaaaaaa", "status": "running"}]

        def cancel_agent(self, sid: str, aid: str) -> dict:
            self.cancel_calls.append((sid, aid))
            return {"ok": True, "sessionId": sid, "agentId": aid, "agents": [{"id": aid, "status": "cancelled"}]}

    fake = FakeAgentManager()
    monkeypatch.setattr(desktop_bridge, "manager", fake)

    async def run(client) -> None:
        headers = {"Authorization": "Bearer secret"}
        get_resp = await client.get("/session/sess-123456789abc/agents", headers=headers)
        assert get_resp.status == 200
        assert (await get_resp.json())["agents"][0]["status"] == "running"
        cancel_resp = await client.post(
            "/session/sess-123456789abc/agents/agent-aaaaaaaaaaaa/cancel",
            headers=headers,
        )
        assert cancel_resp.status == 200
        assert (await cancel_resp.json())["agents"][0]["status"] == "cancelled"

    _plan_client_run(run)
    assert fake.get_calls == ["sess-123456789abc"]
    assert fake.cancel_calls == [("sess-123456789abc", "agent-aaaaaaaaaaaa")]


@pytest.mark.asyncio
async def test_config_rejects_a_bridge_cookie():
    """Cookies are host-scoped; the bridge token must never be accepted from one."""
    client = await _open_test_client()
    try:
        response = await client.get(
            "/config",
            headers={"Cookie": "za_bridge_token=secret"},
        )
        assert response.status == 401
    finally:
        await client.close()


@pytest.mark.parametrize("entry", ["standalone", "launcher"])
def test_desktop_startup_bind_failure_never_initializes_recovery_or_opens_ui(entry, monkeypatch, capsys):
    import sys

    from zero_agent.frontends import launcher

    def occupied(*args, **kwargs):
        raise OSError("in use")

    def fail(*args, **kwargs):
        pytest.fail("startup work ran after a failed bind")

    monkeypatch.setenv("BRIDGE_HOST", "127.0.0.1")
    monkeypatch.setattr(launcher, "HOST", "127.0.0.1")
    monkeypatch.setenv("BRIDGE_PORT", "20913")
    monkeypatch.setattr(launcher, "PORT", 20913)
    monkeypatch.setattr(desktop_bridge.socket, "create_server", occupied)
    monkeypatch.setattr(desktop_bridge, "create_app", fail)
    monkeypatch.setattr(desktop_bridge, "adopt_bridge_token", fail)
    monkeypatch.setattr(desktop_bridge.webbrowser, "open", fail)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=fail, start=fail))
    if entry == "launcher":
        with pytest.raises(SystemExit) as error:
            launcher.main()
        assert error.value.code == 1
    else:
        assert desktop_bridge.main() == 1
    assert "port" in capsys.readouterr().err


def test_launcher_uses_token_reported_by_its_own_bound_bridge(monkeypatch):
    import sys

    from zero_agent.frontends import launcher

    windows = []
    monkeypatch.setattr(launcher, "HOST", "127.0.0.1")
    monkeypatch.setattr(launcher, "PORT", 20913)
    monkeypatch.setattr(launcher.os, "kill", lambda *_: None)
    monkeypatch.setattr(
        desktop_bridge, "run_bridge",
        lambda host, port, on_ready: on_ready("own bridge # token"),
    )
    monkeypatch.setitem(
        sys.modules, "webview",
        SimpleNamespace(create_window=lambda **kwargs: windows.append(kwargs), start=lambda: None),
    )
    launcher.main()
    assert windows[0]["url"] == "http://127.0.0.1:20913/#token=own%20bridge%20%23%20token"


def test_restart_reports_queued_and_interrupted_turns():
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "跑一个长任务")
    manager.session_store.set_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}",
        json.dumps([{"prompt": "排队的问题"}], ensure_ascii=False),
    )
    manager.session_store.set_app_state(
        f"{desktop_bridge._ACTIVE_TURN_KEY_PREFIX}{sess.id}", "1"
    )

    restarted = desktop_bridge.AgentManager()

    restored = restarted.sessions[sess.id]
    contents = [message["content"] for message in restored.messages]
    assert "未执行（服务重启）：排队的问题" in contents
    assert "上次任务在服务重启时中断，请重新发送。" in contents
    assert restored.terminal_status == "interrupted"
    assert restarted.session_store.get_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}"
    ) is None
    assert restarted.session_store.get_app_state(
        f"{desktop_bridge._ACTIVE_TURN_KEY_PREFIX}{sess.id}"
    ) is None


def test_restart_without_markers_adds_no_noise():
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "普通任务")

    restarted = desktop_bridge.AgentManager()

    contents = [m["content"] for m in restarted.sessions[sess.id].messages]
    assert contents == ["普通任务"]
    assert restarted.sessions[sess.id].terminal_status == ""


def test_delete_session_clears_persisted_turn_markers():
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "hello")
    manager.session_store.set_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}", "[]"
    )
    manager.session_store.set_app_state(
        f"{desktop_bridge._ACTIVE_TURN_KEY_PREFIX}{sess.id}", "1"
    )

    manager.delete_session(sess.id)

    assert manager.session_store.get_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}"
    ) is None
    assert manager.session_store.get_app_state(
        f"{desktop_bridge._ACTIVE_TURN_KEY_PREFIX}{sess.id}"
    ) is None


def test_channel_status_requires_an_allow_list_for_every_channel(monkeypatch, tmp_path):
    from zero_agent.frontends import desktop_commands

    config = tmp_path / "config.yaml"
    config.write_text(
        "bots:\n"
        "  discord_bot_token: dc-token\n"
        "  qq_app_id: qq-id\n"
        "  qq_app_secret: qq-secret\n"
        "  fs_app_id: fs-id\n"
        "  fs_app_secret: fs-secret\n"
        "  wecom_bot_id: wecom-id\n"
        "  wecom_secret: wecom-secret\n"
        "  dingtalk_client_id: dt-id\n"
        "  dingtalk_client_secret: dt-secret\n",
        encoding="utf-8",
    )
    for name in (
        "DISCORD_ALLOWED_USERS",
        "QQ_ALLOWED_USERS",
        "FS_ALLOWED_USERS",
        "WECOM_ALLOWED_USERS",
        "DINGTALK_ALLOWED_USERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    monkeypatch.setattr(desktop_commands, "running_services", lambda use_cache=False: {})

    rows = {row["id"]: row for row in desktop_commands.channel_statuses()}

    for channel_id in ("discord", "qq", "feishu", "wecom", "dingtalk"):
        assert rows[channel_id]["configured"] is False, channel_id
        assert any(
            key.endswith("_allowed_users") for key in rows[channel_id]["requiredKeys"]
        ), channel_id


@pytest.mark.asyncio
async def test_memory_profile_endpoints_round_trip(monkeypatch, tmp_path):
    # Keep the run hermetic: the agent's memory dir may be read-only sandboxed.
    # Setting ZA_MEMORY_DIR is not enough here, because the project-level
    # config.yaml takes precedence over the environment. Patch the bridge's
    # config loader instead so the endpoint writes into tmp_path.
    import dataclasses

    base_config = dataclasses.replace(
        desktop_bridge.load_default_config(),
        memory_dir=str(tmp_path / "memory"),
    )
    # This module builds its AgentManager singleton at import time, so patching
    # the class (or `_load_base_config`) has no effect on the instance the
    # request handlers already hold. Rebind the live instance's runtime dirs
    # instead, which is what `_profile_memory_manager()` actually reads.
    monkeypatch.setattr(
        desktop_bridge.manager,
        "memory_dir",
        base_config.memory_dir,
    )
    monkeypatch.setattr(
        desktop_bridge.manager,
        "workspace_dir",
        str(tmp_path / "workspace"),
    )
    client = await _open_test_client()
    try:
        response = await client.get(
            "/memory/profile", headers={"Authorization": "Bearer secret"},
        )
        payload = await response.json()
        assert response.status == 200
        assert payload["ok"] is True
        assert payload["path"].endswith("user_profile.md")
        assert "## Preferences" in payload["profile"]
        assert isinstance(payload["revision"], str) and payload["revision"]
        assert payload["preferences"] == []
        # The editor's revision must cover the exact text it receives,
        # including original line endings.
        with Path(payload["path"]).open("ab") as external:
            external.write(b"\r\n- external\r\n")
        external_read = await client.get(
            "/memory/profile", headers={"Authorization": "Bearer secret"},
        )
        payload = await external_read.json()
        assert payload["profile"].endswith("\r\n- external\r\n")
        revision = payload["revision"]

        saved = await client.post(
            "/memory/profile",
            headers={"Authorization": "Bearer secret"},
            json={
                "profile": "# User Profile\n\n## Preferences\n- 喜欢黑咖啡\n",
                "expected_revision": revision,
            },
        )
        assert saved.status == 200
        stored = await saved.json()
        assert "- 喜欢黑咖啡" in stored["profile"]
        assert stored["revision"] != revision

        fetched = await client.get(
            "/memory/profile", headers={"Authorization": "Bearer secret"},
        )
        assert "- 喜欢黑咖啡" in (await fetched.json())["profile"]
    finally:
        await client.close()


def test_memory_profile_get_waits_for_publication_before_reading_content(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from zero_agent.memory import journal, preferences
    from zero_agent.memory.manager import MemoryManager

    memory = MemoryManager(str(tmp_path / "memory"))
    memory.init_memory()
    monkeypatch.setattr(desktop_bridge.manager, "_profile_memory_manager", lambda: memory)
    profile_path = Path(memory.profile_path)
    displaced = threading.Event()
    reader_waiting = threading.Event()
    mover = journal._move_exclusive
    opener = preferences._open_private

    def wait_to_publish(source, target, **kwargs):
        if target == profile_path:
            displaced.set()
            assert reader_waiting.wait(timeout=5)
        return mover(source, target, **kwargs)

    def open_lock(path, flags):
        if displaced.is_set():
            reader_waiting.set()
        return opener(path, flags)

    monkeypatch.setattr(journal, "_move_exclusive", wait_to_publish)
    monkeypatch.setattr(preferences, "_open_private", open_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        saved = pool.submit(memory.save_user_profile, "published\r\n")
        assert displaced.wait(timeout=5)
        profile = pool.submit(desktop_bridge.manager.memory_profile)
        result = profile.result(timeout=5)
        assert result["profile"] == "published\r\n"
        assert result["revision"] == saved.result(timeout=5)


@pytest.mark.asyncio
async def test_memory_profile_save_requires_revision_and_reports_conflict(
    monkeypatch, tmp_path,
):
    import dataclasses

    base_config = dataclasses.replace(
        desktop_bridge.load_default_config(),
        memory_dir=str(tmp_path / "memory"),
    )
    monkeypatch.setattr(desktop_bridge.manager, "memory_dir", base_config.memory_dir)
    monkeypatch.setattr(
        desktop_bridge.manager, "workspace_dir", str(tmp_path / "workspace"),
    )
    client = await _open_test_client()
    try:
        first = await client.get(
            "/memory/profile", headers={"Authorization": "Bearer secret"},
        )
        stale_revision = (await first.json())["revision"]

        missing = await client.post(
            "/memory/profile",
            headers={"Authorization": "Bearer secret"},
            json={"profile": "# User Profile\n"},
        )
        assert missing.status == 400
        assert "expected_revision" in (await missing.json())["error"]

        # Another writer (the agent tool) replaces the profile.
        from zero_agent.memory.manager import MemoryManager

        other = MemoryManager(
            memory_dir=base_config.memory_dir,
            workspace_dir=str(tmp_path / "workspace"),
        )
        other.write_user_profile("# User Profile\n\n## Preferences\n- 由 Agent 写入\n")

        conflict = await client.post(
            "/memory/profile",
            headers={"Authorization": "Bearer secret"},
            json={
                "profile": "# User Profile\n\n## Preferences\n- 桌面旧内容\n",
                "expected_revision": stale_revision,
            },
        )
        assert conflict.status == 409
        body = await conflict.json()
        assert body["conflict"] is True
        assert body["expectedRevision"] == stale_revision
        assert body["actualRevision"] != stale_revision
        assert "- 由 Agent 写入" in other.read_user_profile()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_memory_preference_endpoints_cas_round_trip(monkeypatch, tmp_path):
    import dataclasses

    base_config = dataclasses.replace(
        desktop_bridge.load_default_config(),
        memory_dir=str(tmp_path / "memory"),
    )
    monkeypatch.setattr(desktop_bridge.manager, "memory_dir", base_config.memory_dir)
    monkeypatch.setattr(
        desktop_bridge.manager, "workspace_dir", str(tmp_path / "workspace"),
    )
    headers = {"Authorization": "Bearer secret"}
    client = await _open_test_client()
    try:
        created = await client.post(
            "/memory/preferences/set",
            headers=headers,
            json={
                "scope": "project_task",
                "project_id": "A",
                "task_kind": "weekly_report",
                "key": "weekly_report.group_by",
                "value": "risk",
                "expected_revision": 0,
            },
        )
        assert created.status == 200
        created_body = await created.json()
        revision = created_body["preference"]["revision"]
        assert revision > 0
        assert created_body["preference"]["scope_token"] == (
            "project:A+task:weekly_report"
        )

        listed = await client.get("/memory/preferences", headers=headers)
        rules = (await listed.json())["preferences"]
        assert len(rules) == 1
        assert rules[0]["value"] == "risk"

        # Stale revision cannot overwrite.
        stale = await client.post(
            "/memory/preferences/set",
            headers=headers,
            json={
                "scope": "project_task",
                "project_id": "A",
                "task_kind": "weekly_report",
                "key": "weekly_report.group_by",
                "value": "person",
                "expected_revision": revision + 99,
            },
        )
        assert stale.status == 409
        stale_body = await stale.json()
        assert stale_body["conflict"] is True
        assert stale_body["actualRevision"] == revision

        withdrawn = await client.post(
            "/memory/preferences/withdraw",
            headers=headers,
            json={
                "scope": "project_task",
                "project_id": "A",
                "task_kind": "weekly_report",
                "key": "weekly_report.group_by",
                "expected_revision": revision,
            },
        )
        assert withdrawn.status == 200
        assert (await withdrawn.json())["removed"]["value"] == "risk"

        # Delete then recreate must not accept the old revision.
        recreated = await client.post(
            "/memory/preferences/set",
            headers=headers,
            json={
                "scope": "project_task",
                "project_id": "A",
                "task_kind": "weekly_report",
                "key": "weekly_report.group_by",
                "value": "risk",
                "expected_revision": 0,
            },
        )
        assert recreated.status == 200
        new_revision = (await recreated.json())["preference"]["revision"]
        assert new_revision > revision
        stale_after_recreate = await client.post(
            "/memory/preferences/withdraw",
            headers=headers,
            json={
                "scope": "project_task",
                "project_id": "A",
                "task_kind": "weekly_report",
                "key": "weekly_report.group_by",
                "expected_revision": revision,
            },
        )
        assert stale_after_recreate.status == 409
        assert (await stale_after_recreate.json())["actualRevision"] == new_revision
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_memory_profile_save_rejects_non_string():
    client = await _open_test_client()
    try:
        response = await client.post(
            "/memory/profile",
            headers={"Authorization": "Bearer secret"},
            json={"profile": 42},
        )
        payload = await response.json()
        assert response.status == 400
        assert payload["ok"] is False
        assert payload["error"] == "profile must be a string"
    finally:
        await client.close()


def test_enqueue_failure_is_reported_instead_of_accepted(monkeypatch):
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "长任务")
    sess.status = "running"

    def boom(*_args, **_kwargs):
        raise RuntimeError("sqlite is read-only")

    monkeypatch.setattr(manager, "_persist_pending_turns", boom)

    with pytest.raises(web.HTTPInternalServerError):
        manager.submit_prompt(sess.id, "排队的请求")

    assert sess.pending_turns == []


def test_promoted_queued_turn_is_not_reported_as_lost(monkeypatch):
    """A crash between persisting the user turn and the dequeue must not lose it."""
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "第一个任务")
    sess.pending_turns.append(
        {"queue_id": "q-crash", "prompt": "排队的问题", "display_content": "排队的问题"}
    )
    manager._persist_pending_turns(sess)
    monkeypatch.setattr(manager, "_mark_turn_active", lambda *_args, **_kwargs: None)

    def crash_after_message(*_args, **_kwargs):
        raise RuntimeError("power loss")

    monkeypatch.setattr(manager, "_persist_pending_turns", crash_after_message)

    with pytest.raises(RuntimeError):
        manager._prepare_next_turn_locked(sess)

    restarted = desktop_bridge.AgentManager()
    contents = [message["content"] for message in restarted.sessions[sess.id].messages]

    assert "排队的问题" in contents
    assert not any(item.startswith("未执行（服务重启）") for item in contents)
    # The prompt became a real turn, so the durable queue entry is dropped.
    assert restarted.session_store.get_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}"
    ) is None


def test_queued_turn_without_persisted_message_is_reported_as_lost():
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "第一个任务")
    manager.session_store.set_app_state(
        f"{desktop_bridge._QUEUE_KEY_PREFIX}{sess.id}",
        json.dumps([{"queue_id": "q-never-started", "prompt": "从未开始的请求"}]),
    )

    restarted = desktop_bridge.AgentManager()
    contents = [m["content"] for m in restarted.sessions[sess.id].messages]

    assert "未执行（服务重启）：从未开始的请求" in contents


def test_add_message_allocates_past_a_stale_in_memory_seq(monkeypatch, tmp_path):
    """A rewind that lowered msg_seq must not collide with stored message ids."""
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "hello")
    manager.add_message(sess, "assistant", "hi")
    sess.msg_seq = 1

    msg = manager.add_message(sess, "user", "again")

    assert msg["id"] == 3
    assert manager.session_store.max_message_id(sess.id) == 3


def test_manager_reconciles_stale_seq_after_restart(monkeypatch, tmp_path):
    """A process restart must lift msg_seq to MAX(message_id) before appending."""
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "hello")
    manager.add_message(sess, "assistant", "hi")
    with sqlite3.connect(os.path.join(manager.sessions_dir, "sessions.sqlite3")) as conn:
        conn.execute("UPDATE sessions SET msg_seq = 1 WHERE id = ?", (sess.id,))

    restarted = desktop_bridge.AgentManager()
    reloaded = restarted.sessions[sess.id]

    assert reloaded.msg_seq == 2
    msg = restarted.add_message(reloaded, "system", "resumed")
    assert msg["id"] == 3
    assert restarted.session_store.max_message_id(sess.id) == 3


def test_frontend_resyncs_sessions_after_bridge_restart() -> None:
    app_js = (
        Path(desktop_bridge.__file__).parent / "desktop" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "async function resyncSessionsAfterReconnect" in app_js
    ready_start = app_js.index("async function markBridgeReady")
    assert "resyncSessionsAfterReconnect" in app_js[ready_start:ready_start + 2600]
    assert "async function waitForBridgeRecovery" in app_js
    closed_start = app_js.index("window.zeroAgent.onBridgeClosed")
    assert "waitForBridgeRecovery" in app_js[closed_start:closed_start + 1600]


def test_frontend_shows_server_error_instead_of_model_outage() -> None:
    app_js = (
        Path(desktop_bridge.__file__).parent / "desktop" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "模型服务暂时不可用" not in app_js
    start = app_js.index("function formatRequestError")
    block = app_js[start:start + 900]
    assert "error?.data?.error" in block
    assert "服务端错误（HTTP ${status}）" in block


def test_restart_without_checkpoint_reports_interrupted_turn() -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "do the thing")
    manager._mark_turn_active(sess, True)

    restarted = desktop_bridge.AgentManager()

    kinds = [m.get("kind") for m in restarted.sessions[sess.id].messages]
    assert "turn_interrupted" in kinds


def test_restart_with_resumable_checkpoint_skips_resend_notice() -> None:
    from zero_agent.core import checkpoint as checkpoint_store

    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "do the thing")
    manager._mark_turn_active(sess, True)
    checkpoint_store.save(
        manager.sessions_dir,
        sess.id,
        {
            "version": checkpoint_store.CHECKPOINT_VERSION,
            "session_id": sess.id,
            "source": "desktop",
            "status": "running",
        },
    )

    restarted = desktop_bridge.AgentManager()

    kinds = [m.get("kind") for m in restarted.sessions[sess.id].messages]
    assert "turn_interrupted" not in kinds


def test_hot_restart_flushes_in_flight_partial_before_exec() -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session()
    manager.add_message(sess, "user", "hello")
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "streamed so far",
        "partial": True,
    }

    manager._flush_partial_assistant(sess)

    assert sess.partial is None
    assert sess.messages[-1]["role"] == "assistant"
    assert sess.messages[-1]["content"] == "streamed so far"
    stored = manager.session_store.load_state()["sessions"][sess.id]["messages"]
    assert stored[-1]["content"] == "streamed so far"


def test_cancel_keeps_partial_output_and_queued_prompt() -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    manager.add_message(sess, "user", "run")
    sess.status = "running"
    sess.partial = {
        "id": sess.msg_seq + 1,
        "role": "assistant",
        "content": "streamed",
        "partial": True,
    }
    sess.pending_turns = [{
        "queue_id": "q1",
        "prompt": "排队测试",
        "display_content": "排队测试",
        "image_ids": [],
    }]

    result = manager.cancel(sess.id)

    assert result["cancelledQueueIds"] == ["q1"]
    assert sess.pending_turns == []
    assistant = [m for m in sess.messages if m["role"] == "assistant"][-1]
    assert assistant["content"] == "streamed"
    queued = [m for m in sess.messages if m.get("kind") == "queued_cancelled"]
    assert len(queued) == 1
    assert queued[0]["content"] == "排队测试"
    stored = manager.session_store.load_state()["sessions"][sess.id]["messages"]
    assert any(m.get("kind") == "queued_cancelled" for m in stored)


def test_pending_turns_surface_in_snapshot_poll_and_state(monkeypatch) -> None:
    manager = desktop_bridge.AgentManager()
    sess = manager.create_session(cwd=manager.workspace_dir)
    manager.add_message(sess, "user", "hi")
    sess.status = "running"
    sess.pending_turns = [{
        "queue_id": "q1",
        "prompt": "p",
        "display_content": "排队中文本",
        "image_ids": [],
    }]

    assert manager.snapshot(sess)["pendingTurns"][0]["content"] == "排队中文本"
    assert manager.messages(sess.id)["pendingTurns"][0]["queueId"] == "q1"
    emitted: list[dict] = []
    monkeypatch.setattr(desktop_bridge.hub, "emit", emitted.append)
    desktop_bridge.emit_session_state(sess, "running")
    assert emitted[-1]["pendingTurns"][0]["content"] == "排队中文本"


def test_frontend_keeps_queued_prompts_and_refreshes_terminal_turn() -> None:
    app_js = (
        Path(desktop_bridge.__file__).parent / "desktop" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "function renderQueuedPrompts" in app_js
    assert "async function refreshSessionFromBridge" in app_js
    poll_start = app_js.index("async function pollSessionMessages")
    assert "refreshSessionFromBridge" in app_js[poll_start:poll_start + 2500]
    assert "queuedPromptIds" in app_js
