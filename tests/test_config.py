"""Tests for core/config.py — YAML config parsing and runtime effects."""

import os

from zero_agent.core.config import (
    AgentConfig,
    LLMBackendConfig,
    _config_mtime,
    default_config_path,
    load_default_config,
    reload_config_if_changed,
)
from zero_agent.llm.failover import AutoFailoverSession
from zero_agent.llm.factory import LLMFactory


def test_from_yaml_loads_failover_thinking_and_log_dir(tmp_path) -> None:
    """YAML 配置应读取 failover、thinking 和 log_dir 字段."""
    log_dir = tmp_path / "logs"
    cost_map = tmp_path / "model_prices_and_context_window.json"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
default_backend: primary
max_turns: 12
workspace_dir: {tmp_path / "workspace"}
memory_dir: {tmp_path / "memory"}
failover_backends:
  - backup
log_dir: {log_dir}
litellm_model_cost_map: ./model_prices_and_context_window.json
llm_backends:
  primary:
    provider: anthropic
    api_key: sk-primary
    api_base: https://api.anthropic.com
    model: claude-test
    thinking_type: enabled
    thinking_budget_tokens: 4096
    litellm_settings:
      drop_params: true
  backup:
    provider: openai
    api_key: sk-backup
    api_base: https://api.openai.com/v1
    model: gpt-test
    vision: true
    vision_model: gpt-vision-test
    vision_max_tokens: 512
    vision_detail: high
    vision_max_pixels: 900000
    vision_max_bytes: 400000
    tool_output_max_chars: 1234
""",
        encoding="utf-8",
    )

    config = AgentConfig.from_yaml(config_path)

    assert config.max_turns == 12
    assert config.failover_backends == ["backup"]
    assert config.log_dir == str(log_dir)
    assert config.litellm_model_cost_map == str(cost_map)
    assert config.llm_backends["primary"].thinking_type == "enabled"
    assert config.llm_backends["primary"].thinking_budget_tokens == 4096
    assert config.llm_backends["primary"].litellm_settings == {"drop_params": True}
    assert config.llm_backends["backup"].vision is True
    assert config.llm_backends["backup"].vision_model == "gpt-vision-test"
    assert config.llm_backends["backup"].vision_max_tokens == 512
    assert config.llm_backends["backup"].vision_detail == "high"
    assert config.llm_backends["backup"].vision_max_pixels == 900000
    assert config.llm_backends["backup"].vision_max_bytes == 400000
    assert config.llm_backends["backup"].tool_output_max_chars == 1234
    assert config.llm_backends["primary"].tool_output_max_chars == 4000


def test_configure_auto_yaml_loads_without_duplicate_backend_name(tmp_path) -> None:
    """自动配置生成的 YAML 应能被 AgentConfig 直接加载。"""
    from zero_agent.utils.configure import _build_config_yaml

    config_path = tmp_path / "wizard.yaml"
    config_path.write_text(
        _build_config_yaml(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            model="gpt-test",
            workspace=str(tmp_path / "workspace"),
        ),
        encoding="utf-8",
    )

    config = AgentConfig.from_yaml(config_path)

    assert config.default_backend == "default"
    assert config.llm_backends["default"].name == "default"
    assert config.llm_backends["default"].provider == "openai"
    assert config.llm_backends["default"].tool_output_max_chars == 4000


def test_from_yaml_defaults_sessions_dir_under_workspace(tmp_path) -> None:
    """YAML 未配置 sessions_dir 时，应默认落在 workspace/sessions."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
llm_backends:
  default:
    provider: openai
    api_key: sk-test
    api_base: https://api.openai.com/v1
    model: gpt-test
""".lstrip(),
        encoding="utf-8",
    )

    config = AgentConfig.from_yaml(config_path)

    assert config.workspace_dir == str(tmp_path / "workspace")
    assert config.sessions_dir == str(tmp_path / "workspace" / "sessions")


def test_factory_applies_yaml_log_dir_to_sessions(tmp_path) -> None:
    """log_dir 配置应传入普通 session 和 failover 包装内的 session."""
    log_dir = str(tmp_path / "logs")
    sessions_dir = str(tmp_path / "workspace" / "sessions")
    config = AgentConfig(
        llm_backends={
            "primary": LLMBackendConfig(
                name="primary",
                provider="anthropic",
                api_key="sk-primary",
                api_base="https://api.anthropic.com",
                model="claude-test",
            ),
            "backup": LLMBackendConfig(
                name="backup",
                provider="openai",
                api_key="sk-backup",
                api_base="https://api.openai.com/v1",
                model="gpt-test",
            ),
        },
        default_backend="primary",
        failover_backends=["backup"],
        log_dir=log_dir,
        sessions_dir=sessions_dir,
    )

    sessions = LLMFactory.create_all_sessions(config)

    primary = sessions["primary"]
    assert isinstance(primary, AutoFailoverSession)
    assert primary.primary._log_dir == log_dir
    assert primary.backups[0]._log_dir == log_dir
    assert primary.primary._sessions_dir == sessions_dir
    assert primary.backups[0]._sessions_dir == sessions_dir
    assert sessions["backup"]._log_dir == log_dir
    assert sessions["backup"]._sessions_dir == sessions_dir


def test_factory_create_from_config_applies_sessions_dir_to_failover_backups(
    tmp_path,
) -> None:
    """create_from_config 的 failover 备份 session 也应写入配置的 sessions_dir."""
    sessions_dir = str(tmp_path / "workspace" / "sessions")
    config = AgentConfig(
        llm_backends={
            "primary": LLMBackendConfig(
                name="primary",
                provider="anthropic",
                api_key="sk-primary",
                api_base="https://api.anthropic.com",
                model="claude-test",
            ),
            "backup": LLMBackendConfig(
                name="backup",
                provider="openai",
                api_key="sk-backup",
                api_base="https://api.openai.com/v1",
                model="gpt-test",
            ),
        },
        default_backend="primary",
        failover_backends=["backup"],
        sessions_dir=sessions_dir,
    )

    session = LLMFactory.create_from_config(config)

    assert isinstance(session, AutoFailoverSession)
    assert session.primary._sessions_dir == sessions_dir
    assert session.backups[0]._sessions_dir == sessions_dir


def test_factory_registers_configured_litellm_cost_map(monkeypatch, tmp_path) -> None:
    """LLMFactory 应按 AgentConfig 注册本地 LiteLLM model cost map."""
    cost_map = str(tmp_path / "model_prices_and_context_window.json")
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
        litellm_model_cost_map=cost_map,
    )
    registered: list[str | None] = []

    monkeypatch.setattr(
        "zero_agent.llm.factory.register_model_cost_map",
        lambda path: registered.append(path) or True,
    )

    LLMFactory.create_all_sessions(config)

    assert registered == [cost_map]


def test_default_config_path_uses_project_config(monkeypatch, tmp_path) -> None:
    """默认配置文件路径应指向项目根目录的 config.yaml."""
    monkeypatch.delenv("ZA_CONFIG_PATH", raising=False)
    monkeypatch.setattr("zero_agent.core.config.PROJECT_ROOT", tmp_path)

    assert default_config_path() == tmp_path / "config.yaml"


def test_load_default_config_prefers_project_config(monkeypatch, tmp_path) -> None:
    """未指定 ZA_CONFIG_PATH 时，应优先读取项目根目录 config.yaml."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
default_backend: local
llm_backends:
  local:
    provider: openai
    api_key: sk-local
    api_base: https://example.invalid/v1
    model: local-test
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.delenv("ZA_CONFIG_PATH", raising=False)
    monkeypatch.setattr("zero_agent.core.config.PROJECT_ROOT", tmp_path)

    config = load_default_config()

    assert config.default_backend == "local"
    assert config.llm_backends["local"].model == "local-test"
    assert getattr(config, "_source_path") == str(config_path)


def test_explicit_yaml_load_seeds_reload_mtime_baseline(tmp_path) -> None:
    """首次显式 YAML 加载后，未修改文件不能触发一次伪热重载。"""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
default_backend: local
llm_backends:
  local:
    provider: openai
    api_key: sk-local
    api_base: https://example.invalid/v1
    model: local-test
""".lstrip(),
        encoding="utf-8",
    )
    _config_mtime.pop(str(config_path), None)

    AgentConfig.from_yaml(config_path)

    assert _config_mtime[str(config_path)] == config_path.stat().st_mtime_ns
    assert reload_config_if_changed(str(config_path)) is None


def test_default_yaml_load_seeds_reload_mtime_baseline(monkeypatch, tmp_path) -> None:
    """默认 YAML 加载也应建立相同的热重载基线。"""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
default_backend: local
llm_backends:
  local:
    provider: openai
    api_key: sk-local
    api_base: https://example.invalid/v1
    model: local-test
""".lstrip(),
        encoding="utf-8",
    )
    _config_mtime.pop(str(config_path), None)
    monkeypatch.delenv("ZA_CONFIG_PATH", raising=False)
    monkeypatch.setattr("zero_agent.core.config.PROJECT_ROOT", tmp_path)

    load_default_config()

    assert _config_mtime[str(config_path)] == config_path.stat().st_mtime_ns
    assert reload_config_if_changed(str(config_path)) is None



def test_from_yaml_loads_api_mode_responses(tmp_path) -> None:
    """YAML with api_mode: responses should set the field correctly."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
default_backend: primary
llm_backends:
  primary:
    provider: openai
    api_key: sk-test
    api_base: https://api.openai.com/v1
    model: gpt-4o
    api_mode: responses
""".lstrip(),
        encoding="utf-8",
    )
    config = AgentConfig.from_yaml(str(config_path))
    assert config.llm_backends["primary"].api_mode == "responses"


def test_from_env_api_mode_invalid_raises(monkeypatch) -> None:
    """ZA_LLM_API_MODE with invalid value raises ConfigError."""
    import pytest
    monkeypatch.setenv("ZA_LLM_API_MODE", "bogus_mode")
    monkeypatch.setenv("ZA_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("ZA_LLM_MODEL", "test-model")
    from zero_agent.core.exceptions import ConfigError
    with pytest.raises(ConfigError, match="ZA_LLM_API_MODE"):
        AgentConfig.from_env()


def test_validate_normalizes_empty_default_backend() -> None:
    config = AgentConfig(llm_backends={"z": LLMBackendConfig(
        name="z", provider="openai", api_key="k", api_base="https://x", model="m"
    )}, default_backend="")
    config.validate()
    assert config.default_backend == "z"


def test_validate_rejects_invalid_backend_without_secret() -> None:
    import pytest
    from zero_agent.core.exceptions import ConfigError
    config = AgentConfig(
        llm_backends={"safe": LLMBackendConfig(
            name="safe", provider="openai", api_key="secret-value", api_base="https://x", model="m"
        )},
        default_backend="missing",
    )
    with pytest.raises(ConfigError) as exc:
        config.validate()
    assert "missing" in str(exc.value)
    assert "safe" in str(exc.value)
    assert "secret-value" not in str(exc.value)


def test_validate_rejects_empty_backend_mapping() -> None:
    import pytest
    from zero_agent.core.exceptions import ConfigError
    with pytest.raises(ConfigError, match="no LLM backends configured"):
        AgentConfig().validate()


def test_validate_rejects_unknown_failover_before_session_construction() -> None:
    import pytest
    from zero_agent.core.exceptions import ConfigError
    config = AgentConfig(
        llm_backends={"primary": LLMBackendConfig(
            name="primary", provider="openai", api_key="key", api_base="https://x", model="m"
        )},
        default_backend="primary",
        failover_backends=["missing"],
    )

    with pytest.raises(ConfigError, match="missing"):
        config.validate()


def test_yaml_api_key_placeholder_resolves_without_exposing_secret(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_BACKEND_KEY", "temporary-secret")
    path = tmp_path / "config.yaml"
    path.write_text("""
default_backend: local
llm_backends:
  local:
    provider: openai
    api_key: ${TEST_BACKEND_KEY}
    api_base: https://example.invalid/v1
    model: local-test
""".lstrip(), encoding="utf-8")
    config = AgentConfig.from_yaml(path)
    assert config.llm_backends["local"].api_key == "temporary-secret"


def test_yaml_api_key_placeholder_failure_names_only_variable(tmp_path, monkeypatch) -> None:
    import pytest
    from zero_agent.core.exceptions import ConfigError
    monkeypatch.delenv("UNSET_BACKEND_KEY", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("""
llm_backends:
  local:
    provider: openai
    api_key: ${UNSET_BACKEND_KEY}
    model: local-test
""".lstrip(), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        AgentConfig.from_yaml(path)
    assert str(exc.value) == "missing environment variable: UNSET_BACKEND_KEY"


def test_extensions_browser_mode_parsing(tmp_path) -> None:
    """``extensions.browser`` accepts auto/on/off and YAML booleans."""
    def load(value: str) -> str:
        config_path = tmp_path / f"browser-{value}.yaml"
        config_path.write_text(
            f"""
default_backend: default
extensions:
  browser: {value}
llm_backends:
  default:
    provider: openai
    api_key: sk-test
    api_base: https://api.openai.com/v1
    model: gpt-test
""",
            encoding="utf-8",
        )
        return AgentConfig.from_yaml(config_path).browser_tools

    assert load("auto") == "auto"
    assert load("true") == "on"
    assert load("false") == "off"
    assert load('"on"') == "on"


def test_extensions_browser_mode_defaults_to_auto(tmp_path) -> None:
    config_path = tmp_path / "browser-default.yaml"
    config_path.write_text(
        """
default_backend: default
llm_backends:
  default:
    provider: openai
    api_key: sk-test
    api_base: https://api.openai.com/v1
    model: gpt-test
""",
        encoding="utf-8",
    )

    assert AgentConfig.from_yaml(config_path).browser_tools == "auto"


def _write_workflow_config(tmp_path, body: str):
    path = tmp_path / "workflow.yaml"
    path.write_text(
        f"""
default_backend: default
llm_backends:
  default:
    provider: openai
    api_key: sk-test
    api_base: https://api.openai.com/v1
    model: gpt-test
{body}
""",
        encoding="utf-8",
    )
    return AgentConfig.from_yaml(path)


def test_permission_and_hot_reload_defaults(tmp_path) -> None:
    config = _write_workflow_config(tmp_path, "")

    assert config.permission_mode == "full"
    assert config.extensions_hot_reload is True
    assert config.extensions_core_restart is True


def test_permission_and_hot_reload_are_parsed(tmp_path) -> None:
    config = _write_workflow_config(
        tmp_path,
        """
permissions:
  mode: ask
extensions:
  hot_reload: false
  core_restart: "false"
""",
    )

    assert config.permission_mode == "ask"
    assert config.extensions_hot_reload is False
    assert config.extensions_core_restart is False


def test_invalid_permission_mode_falls_back_to_ask(tmp_path) -> None:
    config = _write_workflow_config(
        tmp_path,
        """
permissions:
  mode: yolo
""",
    )

    assert config.permission_mode == "ask"


def test_permission_mode_reads_env(monkeypatch) -> None:
    monkeypatch.setenv("ZA_PERMISSION_MODE", "ask")
    monkeypatch.setenv("ZA_HOT_RELOAD", "0")
    monkeypatch.setenv("ZA_CORE_RESTART", "false")

    config = AgentConfig.from_env()

    assert config.permission_mode == "ask"
    assert config.extensions_hot_reload is False
    assert config.extensions_core_restart is False


def test_write_roots_expand_home_and_resolve_against_config_dir(tmp_path) -> None:
    """The sandbox silently drops relative roots, so both forms must be absolute."""
    config = _write_workflow_config(
        tmp_path,
        """
extensions:
  write_roots:
    - ~/.zeroagent
    - relative/cache
""",
    )

    home_root, relative_root = config.extra_write_roots

    assert home_root == os.path.expanduser("~/.zeroagent")
    assert os.path.isabs(home_root)
    assert relative_root == str(tmp_path / "relative" / "cache")
    assert os.path.isabs(relative_root)


def test_write_roots_default_to_empty_list(tmp_path) -> None:
    config = _write_workflow_config(tmp_path, "")

    assert config.extra_write_roots == []
