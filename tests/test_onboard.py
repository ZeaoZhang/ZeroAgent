"""First-run configuration via the same entry point as zero-agent onboard."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from zero_agent.core.config import load_default_config
from zero_agent.utils import configure


@pytest.fixture
def destination(tmp_path, monkeypatch):
    config = tmp_path / "profile" / "agent.yaml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    monkeypatch.setenv("ZA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("ZA_LLM_API_KEY", "test: secret # not a comment")
    monkeypatch.setenv("ZA_LLM_MODEL", "on")
    monkeypatch.setenv("ZA_LLM_API_BASE", "http://localhost:8080/v1")
    for name in ("ZA_WORKSPACE_DIR", "ZA_MEMORY_DIR", "ZA_SESSIONS_DIR"):
        monkeypatch.delenv(name, raising=False)
    return config


def test_auto_writes_private_loadable_config_without_copying_environment_secret(
    destination, monkeypatch, capsys
):
    monkeypatch.setenv("ZA_WORKSPACE_DIR", "custom: dir #1")
    monkeypatch.setenv("ZA_MEMORY_DIR", "~/notes")
    assert configure.main(["--auto"]) == 0
    assert "test: secret" not in destination.read_text()
    assert "test: secret" not in str(capsys.readouterr())
    if os.name == "posix":
        assert destination.stat().st_mode & 0o077 == 0
    config = load_default_config()
    config.validate()
    backend = config.llm_backends["default"]
    assert backend.model == "on"
    assert backend.api_key == os.environ["ZA_LLM_API_KEY"]
    assert Path(config.workspace_dir) == destination.parent / "custom: dir #1"
    assert Path(config.sessions_dir) == Path(config.workspace_dir) / "sessions"
    assert Path(config.memory_dir) == Path.home() / "notes"
    assert config.permission_mode == "ask"


def test_onboard_refuses_existing_config_and_backup_before_prompt(destination):
    destination.parent.mkdir()
    destination.write_text("hand written")
    backup = destination.with_suffix(".yaml.bak")
    backup.write_text("keep backup")
    assert configure.main([]) != 0
    assert configure.main(["--auto"]) != 0
    assert destination.read_text() == "hand written"
    assert backup.read_text() == "keep backup"


def test_auto_does_not_follow_dangling_link(destination):
    destination.parent.mkdir()
    other = destination.parent / "outside"
    destination.symlink_to(other)
    assert configure.main(["--auto"]) != 0
    assert destination.is_symlink() and not other.exists()


def test_auto_missing_key_is_actionable_without_partial_config(destination, monkeypatch, capsys):
    monkeypatch.delenv("ZA_LLM_API_KEY")
    assert configure.main(["--auto"]) != 0
    assert "ZA_LLM_API_KEY" in capsys.readouterr().err
    assert not destination.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_interactive_confirmation_secures_credentials_and_uses_profile_paths(
    destination, monkeypatch, capsys
):
    answers = iter(["4", "https://user:fake-password@localhost", "", "custom", "", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(configure, "getpass", lambda _: "synthetic: marker # 1")
    assert configure.main([]) == 0
    captured = str(capsys.readouterr())
    assert "synthetic" not in captured and "fake-password" not in captured
    assert destination.stat().st_mode & 0o077 == 0
    config = load_default_config()
    assert config.llm_backends["default"].api_key == "synthetic: marker # 1"
    assert Path(config.workspace_dir) == destination.parent / "workspace"


def test_windows_interactive_saves_only_an_environment_key_reference(
    destination, monkeypatch, capsys
):
    answers = iter(["1", "1", "", "y"])
    monkeypatch.setattr(configure, "platform", "win32")
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(configure, "getpass", lambda _: pytest.fail("Windows must not ask for a key"))
    assert configure.main([]) == 0
    assert "${ZA_LLM_API_KEY}" in destination.read_text(encoding="utf-8")
    assert "test: secret" not in destination.read_text(encoding="utf-8") + str(capsys.readouterr())
    assert load_default_config().llm_backends["default"].api_key == os.environ["ZA_LLM_API_KEY"]


def test_windows_interactive_requires_environment_key_without_creating_a_file(
    destination, monkeypatch, capsys
):
    monkeypatch.setattr(configure, "platform", "win32")
    monkeypatch.delenv("ZA_LLM_API_KEY")
    assert configure.main([]) != 0
    assert "ZA_LLM_API_KEY" in capsys.readouterr().err
    assert not destination.exists()


def test_windows_auto_refuses_to_persist_passwords_in_api_urls(destination, monkeypatch, capsys):
    monkeypatch.setattr(configure, "platform", "win32")
    monkeypatch.setenv("ZA_LLM_API_BASE", "https://user:synthetic-password@localhost/v1")
    assert configure.main(["--auto"]) != 0
    diagnostic = capsys.readouterr().err
    assert "API Base URL" in diagnostic
    assert "synthetic-password" not in diagnostic
    assert not destination.exists()


@pytest.mark.parametrize("auto", [False, True])
def test_windows_refuses_api_base_query_before_publishing_config(
    destination, monkeypatch, capsys, auto,
):
    endpoint = "https://localhost/v1?access_token=synthetic-query-marker"
    monkeypatch.setattr(configure, "platform", "win32")
    if auto:
        monkeypatch.setenv("ZA_LLM_API_BASE", endpoint)
    else:
        answers = iter(["4", endpoint, "", "custom", "", "y"])
        monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert configure.main(["--auto"] if auto else []) != 0
    diagnostics = capsys.readouterr()
    assert "API Base URL" in diagnostics.err
    assert "synthetic-query-marker" not in diagnostics.out + diagnostics.err
    assert not destination.exists()
