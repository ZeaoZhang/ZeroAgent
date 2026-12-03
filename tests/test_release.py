"""候选发布：暂存、隔离校验、基础哈希比对、发布与回退."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from zero_agent.core import hot_restart, self_prompt
from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.extensions import runtime as runtime_module
from zero_agent.extensions.runtime import ExtensionRuntime
from zero_agent.release import guard
from zero_agent.release.apply import release_candidate, rollback_candidate
from zero_agent.release.cli import main as release_main
from zero_agent.release.store import (
    CandidateError,
    CandidateStore,
    file_sha256,
    propose_candidate,
)
from zero_agent.release.verify import _verify_candidate, verify_candidate
from zero_agent.tools.registry import ToolRegistry

PLUGIN_V1 = "def setup(ctx):\n    return 'v1'\n"
PLUGIN_V2 = "def setup(ctx):\n    return 'v2'\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _config(tmp_path: Path, *, mode: str = "full") -> AgentConfig:
    for name in ("ws", "mem", "sessions", "home", "logs"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return AgentConfig(
        llm_backends={
            "d": LLMBackendConfig(
                name="d",
                provider="openai",
                api_key="test-key",
                api_base="https://example.invalid/v1",
                model="test-model",
            )
        },
        default_backend="d",
        workspace_dir=str(tmp_path / "ws"),
        memory_dir=str(tmp_path / "mem"),
        sessions_dir=str(tmp_path / "sessions"),
        extensions_home=str(tmp_path / "home"),
        log_dir=str(tmp_path / "logs"),
        permission_mode=mode,
    )


def _store(tmp_path: Path, *, mode: str = "full") -> CandidateStore:
    project = tmp_path / "project"
    (project / "zero_agent").mkdir(parents=True, exist_ok=True)
    (project / "tests").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    (home / "extensions").mkdir(parents=True, exist_ok=True)
    (home / "skills").mkdir(parents=True, exist_ok=True)
    memory = tmp_path / "memory"
    (memory / "sops").mkdir(parents=True, exist_ok=True)
    config = project / "config.yaml"
    config.write_text(
        "llm_backends:\n"
        "  d:\n"
        "    provider: openai\n"
        "    api_key: test-key\n"
        "    api_base: https://example.invalid/v1\n"
        "    model: test-model\n"
        f"workspace_dir: {tmp_path / 'ws'}\n"
        f"memory_dir: {memory}\n"
        f"extensions:\n  home: {home}\n  enabled: true\n"
        f"permissions:\n  mode: {mode}\n",
        encoding="utf-8",
    )
    store = CandidateStore(
        root=tmp_path / "candidates",
        home=home,
        project_root_path=project,
        extensions_home=home,
        memory_dir=memory,
        config_path=config,
    )
    return store


def _fake_replay(
    *,
    passed: bool = True,
    skipped: bool = False,
    count: int = 1,
    mode: str = "real",
    outbound: int = 0,
):
    def replay(replay_env: dict, report_path: Path) -> dict:
        report = {
            "report_version": 1,
            "mode": mode,
            "passed": passed,
            "skipped": skipped,
            "outbound_attempts": outbound,
            "sandbox": {
                "enforced": True,
                "permission_mode": "ask",
                "blocked_attempts": 0,
            },
            "cases": [
                {
                    "name": f"week-{index}",
                    "passed": passed,
                    "skipped": skipped,
                    "failures": [] if passed else ["regression"],
                }
                for index in range(count)
            ],
            "summary": {
                "total": count,
                "passed": count if passed else 0,
                "failed": 0 if passed else count,
            },
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report), encoding="utf-8")
        return {
            "command": ["fake-personal-work"],
            "returncode": 0,
            "report": report,
            "report_sha256": file_sha256(report_path),
            "sandbox": {"applied": True, "kind": "test-injected"},
        }

    return replay


def _fake_test_runner(ok: bool = True):
    def run(record, store, run_dir, core_repo):
        return [{
            "name": "tests",
            "command": ["fake-pytest"],
            "returncode": 0 if ok else 1,
            "ok": ok,
            "stdout_tail": "",
            "stderr_tail": "",
            "error": "" if ok else "regression",
        }]

    return run


def _release(
    monkeypatch: pytest.MonkeyPatch,
    store: CandidateStore,
    record_id: str,
    *,
    replay=None,
    test_runner=None,
):
    """Pytest-only substitution: public release API accepts no fake verifier."""

    import zero_agent.release.apply as apply_module

    def fake_verify(store_arg, record_id_arg, *, timeout):
        return _verify_candidate(
            store_arg,
            record_id_arg,
            timeout=timeout,
            replay_runner=replay or _fake_replay(),
            test_runner=test_runner,
        )

    monkeypatch.setattr(apply_module, "verify_candidate", fake_verify)
    return apply_module.release_candidate(store, record_id)


class TestStaging:
    def test_propose_writes_only_to_candidate_dir(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        source = tmp_path / "new_plugin.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"

        record = propose_candidate(
            store, kind="plugin", name="demo", source=source,
        )

        assert record.status == "staged"
        assert record.candidate_sha256
        assert not live.exists(), "propose must not touch the live plugin path"
        assert record.directory.is_dir()
        assert not str(record.directory).startswith(str(live.parent))
        assert (record.directory / "stage" / "demo.py").read_text(encoding="utf-8") == PLUGIN_V2
        assert record.targets[0]["missing"] is True

    def test_candidate_dir_is_not_a_plugin(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        nested = home / "extensions" / "candidate_releases" / "evil.py"
        _write(nested, PLUGIN_V2)

        assert runtime_module.discover(home) == []

    def test_cli_propose_and_list(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        store = _store(tmp_path)
        source = tmp_path / "new_plugin.py"
        _write(source, PLUGIN_V2)

        assert release_main([
            "propose", "--config", str(store.config_path), "--root", str(store.root),
            "--kind", "plugin", "--name", "demo", "--source", str(source), "--json",
        ]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "staged"

        assert release_main([
            "list", "--config", str(store.config_path), "--root", str(store.root), "--json",
        ]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [item["id"] for item in listed] == [payload["id"]]


class TestVerificationFailures:
    def test_syntax_error_blocks_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "bad.py"
        _write(source, "def setup(ctx):\n    return (\n")
        live = store.extensions_home / "extensions" / "bad.py"
        _write(live, PLUGIN_V1)

        record = propose_candidate(store, kind="plugin", name="bad", source=source)
        with pytest.raises(CandidateError, match="release blocked"):
            _release(monkeypatch, store, record.id)

        assert live.read_text(encoding="utf-8") == PLUGIN_V1
        assert store.get(record.id).status == "verification_failed"

    def test_behavior_regression_blocks_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V1)

        record = propose_candidate(store, kind="plugin", name="demo", source=source)
        with pytest.raises(CandidateError, match="behavior replay"):
            _release(monkeypatch, store, record.id, replay=_fake_replay(passed=False))

        assert live.read_text(encoding="utf-8") == PLUGIN_V1
        assert store.get(record.id).status == "verification_failed"

    def test_skipped_or_empty_replay_is_rejected(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        skipped = _verify_candidate(
            store, record.id, replay_runner=_fake_replay(skipped=True),
        )
        assert skipped.passed is False

        empty = _verify_candidate(
            store, record.id, replay_runner=_fake_replay(count=0),
        )
        assert empty.passed is False

    def test_offline_fixtures_mode_is_rejected(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        result = _verify_candidate(
            store, record.id,
            replay_runner=_fake_replay(mode="offline-fixtures"),
        )
        assert result.passed is False
        assert any("mode" in error for error in result.errors)

    def test_outbound_attempt_is_rejected(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        result = _verify_candidate(
            store, record.id,
            replay_runner=_fake_replay(outbound=1),
        )
        assert result.passed is False
        assert any("outbound" in error for error in result.errors)

    def test_real_sandbox_is_required_for_publication_replay(self) -> None:
        from zero_agent.release.verify import _evaluate_replay

        report = {
            "report_version": 1,
            "mode": "real",
            "passed": True,
            "outbound_attempts": 0,
            "sandbox": {
                "enforced": True,
                "permission_mode": "ask",
                "blocked_attempts": 0,
            },
            "cases": [{"name": "week1", "passed": True, "skipped": False}],
            "summary": {"total": 1, "passed": 1, "failed": 0},
        }
        ok, error = _evaluate_replay(
            {
                "returncode": 0,
                "report": report,
                "report_sha256": "abc",
                "sandbox": {"applied": False, "reason": "sandbox unavailable"},
            },
            require_sandbox=True,
        )
        assert ok is False
        assert "sandbox" in error

    def test_evaluator_blocked_attempts_are_rejected(self) -> None:
        from zero_agent.release.verify import _evaluate_replay

        report = {
            "report_version": 1,
            "mode": "real",
            "passed": True,
            "outbound_attempts": 0,
            "sandbox": {
                "enforced": True,
                "permission_mode": "ask",
                "blocked_attempts": 1,
            },
            "cases": [{"name": "week1", "passed": True, "skipped": False, "failures": []}],
            "summary": {"total": 1, "passed": 1, "failed": 0},
        }
        ok, error = _evaluate_replay(
            {"returncode": 0, "report": report, "report_sha256": "abc"},
            require_sandbox=False,
        )
        assert ok is False
        assert "blocked" in error

    def test_publication_command_never_uses_offline_fixtures(self) -> None:
        from zero_agent.release.verify import _personal_work_command

        command = _personal_work_command(
            {
                "config": "/tmp/config.yaml",
                "workspace": "/tmp/ws",
                "memory_dir": "/tmp/mem",
                "extensions_home": "/tmp/ext",
                "project_root": "/tmp/project",
            },
            Path("/tmp/report.json"),
            timeout=120,
        )
        assert "--offline" not in command
        assert "--scenario" in command and "all" in command
        assert "--arm" in command and "both" in command
        assert "--no-deliver" in command
        assert "--timeout" in command

    def test_tampered_stage_content_cannot_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)
        assert _verify_candidate(store, record.id, replay_runner=_fake_replay()).passed
        (record.directory / "stage" / "demo.py").write_text(PLUGIN_V1, encoding="utf-8")

        with pytest.raises(CandidateError, match="staged content changed"):
            _release(monkeypatch, store, record.id)


class TestStaleBase:
    def test_user_edit_between_propose_and_release_is_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V1)

        record = propose_candidate(store, kind="plugin", name="demo", source=source)
        _write(live, "# intentional developer edit\n")

        with pytest.raises(CandidateError, match="base changed"):
            _release(monkeypatch, store, record.id)

        assert live.read_text(encoding="utf-8") == "# intentional developer edit\n"
        assert guard.unverified_plugin_error(live, home=store.extensions_home) == ""

    def test_deleted_base_is_not_recreated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V1)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)
        live.unlink()

        with pytest.raises(CandidateError, match="missing"):
            _release(monkeypatch, store, record.id)
        assert not live.exists()


class TestPromotionAndRollback:
    def test_public_release_has_no_fake_verifier_hooks(self) -> None:
        import inspect

        parameters = inspect.signature(release_candidate).parameters
        assert "replay_runner" not in parameters
        assert "test_runner" not in parameters

    def test_release_applies_and_rollback_restores_last_good(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        monkeypatch.setenv("ZA_RELEASE_ROOT", str(store.root))
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V1)

        record = propose_candidate(store, kind="plugin", name="demo", source=source)
        assert record.targets[0]["base_sha256"] == file_sha256(live)
        result = _release(monkeypatch, store, record.id)

        assert result.passed
        assert live.read_text(encoding="utf-8") == PLUGIN_V2
        released = store.get(record.id)
        assert released.status == "released"
        assert released.targets[0]["base_sha256"] == record.targets[0]["base_sha256"]
        backup = Path(released.release["backup_dir"])
        assert (backup / "backup.json").is_file()
        backup_data = json.loads((backup / "backup.json").read_text(encoding="utf-8"))
        assert backup_data["entries"][0]["base_sha256"] == released.targets[0]["base_sha256"]

        # An intentional edit after release blocks rollback (preserve user work).
        _write(live, "# later user edit\n")
        with pytest.raises(CandidateError, match="changed after release"):
            rollback_candidate(store, record.id)
        assert live.read_text(encoding="utf-8") == "# later user edit\n"

        # Put the released content back; rollback then restores the base.
        _write(live, PLUGIN_V2)
        rolled = rollback_candidate(store, record.id)
        assert rolled.status == "rolled_back"
        assert live.read_text(encoding="utf-8") == PLUGIN_V1

    def test_rollback_removes_new_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        source = tmp_path / "new.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "new.py"
        record = propose_candidate(store, kind="plugin", name="new", source=source)

        _release(monkeypatch, store, record.id)
        assert live.is_file()
        rollback_candidate(store, record.id)
        assert not live.exists()

    def test_core_release_uses_candidate_sources_and_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        live = store.project_root / "zero_agent" / "core" / "hot_restart.py"
        _write(live, "VALUE = 1\n")
        test_file = store.project_root / "tests" / "test_hot_restart.py"
        _write(test_file, "def test_ok():\n    assert True\n")
        source = tmp_path / "hot_restart_v2.py"
        _write(source, "VALUE = 2\n")

        record = propose_candidate(
            store,
            kind="core",
            name="hot_restart",
            source=source,
            target="zero_agent/core/hot_restart.py",
            tests=["tests/test_hot_restart.py"],
        )
        _release(
            monkeypatch,
            store,
            record.id,
            test_runner=_fake_test_runner(),
        )
        assert live.read_text(encoding="utf-8") == "VALUE = 2\n"
        backup = Path(store.get(record.id).release["backup_dir"])
        assert (backup / "files" / "core" / "hot_restart.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        rollback_candidate(store, record.id)
        assert live.read_text(encoding="utf-8") == "VALUE = 1\n"

    def test_failed_test_check_blocks_core_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        live = store.project_root / "zero_agent" / "core" / "hot_restart.py"
        _write(live, "VALUE = 1\n")
        _write(store.project_root / "tests" / "test_hot_restart.py", "def test_ok():\n    pass\n")
        source = tmp_path / "v2.py"
        _write(source, "VALUE = 2\n")
        record = propose_candidate(
            store, kind="core", name="hot_restart", source=source,
            target="zero_agent/core/hot_restart.py",
            tests=["tests/test_hot_restart.py"],
        )

        with pytest.raises(CandidateError, match="compile/import/tests"):
            _release(
                monkeypatch,
                store,
                record.id,
                test_runner=_fake_test_runner(ok=False),
            )
        assert live.read_text(encoding="utf-8") == "VALUE = 1\n"


class TestActivationGuard:
    def test_unverified_core_bytes_block_hot_restart_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = _store(tmp_path)
        monkeypatch.setenv("ZA_RELEASE_ROOT", str(store.root))
        package = store.project_root / "zero_agent"
        for relative in (
            "__init__.py",
            "core/__init__.py",
            "core/agent.py",
            "core/loop.py",
            "extensions/__init__.py",
            "extensions/runtime.py",
            "extensions/context.py",
            "runners/__init__.py",
            "runners/cli.py",
        ):
            _write(package / relative, "\n")
        target = package / "core" / "agent.py"
        source = tmp_path / "agent_new.py"
        _write(source, "VALUE = 2\n")
        record = propose_candidate(
            store, kind="core", name="agent", source=source,
            target="zero_agent/core/agent.py",
        )

        # Simulate copying candidate bytes to live without calling release.
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        ok, error = hot_restart.validate_core(package, candidate_home=store.extensions_home)
        assert ok is False
        assert "unverified candidate" in error

        # Developer edits that are not candidate bytes are not blocked.
        target.write_text("VALUE = 9\n", encoding="utf-8")
        assert guard.unverified_core_change(package) == ""

    def test_released_candidate_is_allowed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(tmp_path)
        monkeypatch.setenv("ZA_RELEASE_ROOT", str(store.root))
        source = tmp_path / "v2.py"
        _write(source, PLUGIN_V2)
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V1)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        # Before release, candidate bytes live in extensions/ must not load.
        live.write_text(PLUGIN_V2, encoding="utf-8")
        runtime = ExtensionRuntime(registry=ToolRegistry(), home=store.extensions_home)
        report = runtime.sync_plugins()
        assert "demo" in report["failed"]
        assert runtime.registry.get("demo") is None

        # Release; now the same bytes are allowed through normal reload.
        live.write_text(PLUGIN_V1, encoding="utf-8")
        _release(monkeypatch, store, record.id)
        report = runtime.sync_plugins(force=True)
        assert "demo" in report["loaded"]
        assert guard.unverified_plugin_error(live, home=store.extensions_home) == ""


class TestToolProvenance:
    def test_assistant_file_tool_write_blocks_activation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from zero_agent.release.provenance import record_assistant_write

        store = _store(tmp_path)
        monkeypatch.setenv("ZA_RELEASE_ROOT", str(store.root))
        package = store.project_root / "zero_agent"
        target = package / "core" / "agent.py"
        _write(target, "VALUE = 1\n")
        record_assistant_write(
            target,
            home=store.extensions_home,
            project_root_path=store.project_root,
            memory_dir=store.memory_dir,
            tool="file_write",
        )

        assert "assistant file-tool write" in guard.unverified_core_change(package)

        # A later manual edit changes the hash: not attributable to the tool
        # write, so normal developer edits are not claimed as hermetic.
        target.write_text("VALUE = 2\n", encoding="utf-8")
        assert guard.unverified_core_change(package) == ""

    def test_assistant_plugin_write_blocks_reload(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from zero_agent.release.provenance import record_assistant_write

        store = _store(tmp_path)
        monkeypatch.setenv("ZA_RELEASE_ROOT", str(store.root))
        live = store.extensions_home / "extensions" / "demo.py"
        _write(live, PLUGIN_V2)
        record_assistant_write(
            live,
            home=store.extensions_home,
            project_root_path=store.project_root,
            memory_dir=store.memory_dir,
            tool="file_patch",
        )

        assert "assistant file-tool write" in guard.unverified_plugin_error(
            live, home=store.extensions_home,
        )


class TestReplayInputs:
    def test_replay_env_has_no_live_plugins_or_secrets(
        self, tmp_path: Path,
    ) -> None:
        from zero_agent.release.verify import _prepare_replay_env

        store = _store(tmp_path)
        secret = "live-channel-secret"
        _write(
            store.config_path,
            "llm_backends:\n"
            "  d:\n    provider: openai\n    api_key: live-model-key\n"
            "    api_base: https://example.invalid/v1\n    model: test-model\n"
            "bots:\n  telegram:\n    token: " + secret + "\n",
        )
        _write(store.extensions_home / "extensions" / "other.py", PLUGIN_V2)
        source = tmp_path / "demo.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        run_dir = tmp_path / "run"
        replay = _prepare_replay_env(
            record, store, run_dir, core_repo=None, require_config=False,
        )
        config_text = Path(replay["config"]).read_text(encoding="utf-8")
        assert secret not in config_text
        assert "live-model-key" not in config_text
        assert not (Path(replay["extensions_home"]) / "extensions" / "other.py").exists()
        assert (Path(replay["extensions_home"]) / "extensions" / "demo.py").is_file()

    def test_publication_requires_dedicated_replay_config(
        self, tmp_path: Path,
    ) -> None:
        from zero_agent.release.verify import _prepare_replay_env

        store = _store(tmp_path)
        source = tmp_path / "demo.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        with pytest.raises(CandidateError, match="replay-config"):
            _prepare_replay_env(
                record, store, tmp_path / "run", core_repo=None, require_config=True,
            )

    def test_replay_config_is_whitelisted(self, tmp_path: Path) -> None:
        from zero_agent.release.verify import _prepare_replay_env

        store = _store(tmp_path)
        store.replay_config = tmp_path / "replay.yaml"
        _write(
            store.replay_config,
            "llm_backends:\n"
            "  replay:\n    provider: openai\n    api_key: replay-key\n"
            "    api_base: http://127.0.0.1:9999/v1\n    model: local-model\n"
            "default_backend: replay\n"
            "bots:\n  telegram:\n    token: should-not-appear\n",
        )
        source = tmp_path / "demo.py"
        _write(source, PLUGIN_V2)
        record = propose_candidate(store, kind="plugin", name="demo", source=source)

        replay = _prepare_replay_env(
            record, store, tmp_path / "run", core_repo=None, require_config=True,
        )
        config_text = Path(replay["config"]).read_text(encoding="utf-8")
        assert "replay-key" in config_text
        assert "should-not-appear" not in config_text
        assert "bots" not in config_text


class TestSelfPrompt:
    def test_prompt_explains_candidate_release(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        zh = self_prompt.build(config, "zh")
        en = self_prompt.build(config, "en")

        assert "candidate_releases" in zh
        assert "python -m zero_agent.release propose" in zh
        assert "full 模式同样执行" in zh
        assert "candidate_releases" in en
        assert "python -m zero_agent.release propose" in en
        assert "Direct user/developer edits" in en
