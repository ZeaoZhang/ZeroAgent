"""交互式配置向导 — ZeroAgent 终端配置助手.

引导用户完成 LLM 提供商选择、API Key 输入、模型选择等，
首次创建 config.yaml（支持 ZA_CONFIG_PATH，不替换已有配置）。

用法:
    python -m zero_agent.utils.configure          # 交互模式
    python -m zero_agent.utils.configure --auto   # 自动模式（从环境变量）
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import warnings
from getpass import GetPassWarning, getpass
from sys import platform
from urllib.parse import urlsplit

import yaml

from zero_agent.core.config import default_config_path

_KEY_ENV = "ZA_LLM_API_KEY"
_KEY_REFERENCE = "${ZA_LLM_API_KEY}"


# 预定义提供商配置
PROVIDERS: dict[str, dict] = {
    "1": {
        "name": "Anthropic (Claude)",
        "provider": "anthropic",
        "api_base": "https://api.anthropic.com",
        "models": [
            "claude-sonnet-4-6",
            "claude-opus-4-7",
            "claude-haiku-4-5",
        ],
    },
    "2": {
        "name": "OpenAI",
        "provider": "openai",
        "api_base": "https://api.openai.com/v1",
        "models": [
            "gpt-4o",
            "gpt-4o-mini",
            "gpt-4.1",
        ],
    },
    "3": {
        "name": "DeepSeek",
        "provider": "deepseek",
        "api_base": "https://api.deepseek.com/v1",
        "models": [
            "deepseek-chat",
            "deepseek-reasoner",
        ],
    },
    "4": {
        "name": "兼容 OpenAI 的自定义提供商",
        "provider": "openai",
        "api_base": "",
        "models": [],
    },
}


def main(argv: list[str] | None = None) -> int:
    """Run first-time configuration without starting an agent."""
    parser = argparse.ArgumentParser(
        prog="zero-agent onboard", allow_abbrev=False,
        description="首次创建配置；设置 ZA_CONFIG_PATH 可选择其他文件，不覆盖已有配置。",
    )
    parser.add_argument(
        "--auto", action="store_true", help="从环境变量配置；运行时仍需设置 ZA_LLM_API_KEY"
    )
    args = parser.parse_args(argv)
    try:
        if os.path.lexists(default_config_path()):
            raise FileExistsError
        print(f"ZeroAgent 配置向导 — {default_config_path()}")
        if args.auto:
            _auto_configure()
        else:
            _interactive_configure()
        return 0
    except FileExistsError:
        print("已有配置，未覆盖。请选择新的 ZA_CONFIG_PATH。", file=sys.stderr)
    except (EOFError, KeyboardInterrupt, GetPassWarning):
        print("已取消。请在交互终端配置，或使用 --auto。", file=sys.stderr)
    except _UnsafeApiBase:
        print("Windows 配置的 API Base URL 不得包含用户名、密码或查询参数。", file=sys.stderr)
    except (OSError, RuntimeError, ValueError):
        print("无法创建配置，请检查 ZA_CONFIG_PATH 和写入权限。", file=sys.stderr)
    except _MissingInput as exc:
        print(f"需要设置 {exc}", file=sys.stderr)
    return 1


class _MissingInput(Exception):
    """Missing field name only; never include the supplied value."""


class _UnsafeApiBase(Exception):
    """API URL containing credentials that should not be saved."""


def _validate_api_base(api_base: str) -> None:
    if platform == "win32":
        url = urlsplit(api_base)
        # Provider-specific query parameter names cannot identify all secrets.
        if url.username is not None or url.query:
            raise _UnsafeApiBase


def _auto_configure() -> None:
    """从环境变量自动生成配置."""
    provider = os.environ.get("ZA_LLM_PROVIDER", "anthropic").strip()
    default_base = next(
        (info["api_base"] for info in PROVIDERS.values() if info["provider"] == provider),
        "",
    )
    api_base = os.environ.get("ZA_LLM_API_BASE", default_base)
    _validate_api_base(api_base)
    for name in (_KEY_ENV, "ZA_LLM_MODEL"):
        if not os.environ.get(name, "").strip():
            raise _MissingInput(name)
    _write_config(_build_config_yaml(
        provider, _KEY_REFERENCE, api_base, os.environ["ZA_LLM_MODEL"].strip(),
        os.environ.get("ZA_WORKSPACE_DIR") or "./workspace",
    ))
    print("使用环境变量引用，运行时请保持 ZA_LLM_API_KEY 已设置。")


def _interactive_configure() -> None:
    """交互式配置向导."""
    use_env_key = platform == "win32"
    if use_env_key and not os.environ.get(_KEY_ENV, "").strip():
        raise _MissingInput(_KEY_ENV)

    # 步骤 1: 提供商选择
    print("\n可选 LLM 提供商:")
    for key, info in PROVIDERS.items():
        print(f"  [{key}] {info['name']}")

    provider_choice = _prompt("\n选择提供商", default="1")

    if provider_choice in PROVIDERS:
        provider_info = PROVIDERS[provider_choice]
        provider = provider_info["provider"]
        api_base = provider_info["api_base"]
        available_models = provider_info["models"]
    else:
        # 自定义
        provider = _prompt("  提供商标识 (如 openai, anthropic)")
        api_base = _prompt("  API Base URL")
        available_models = []

    # 步骤 2: 自定义 API Base（如需要）
    if provider_choice == "4":
        api_base = _prompt("  API Base URL (如 https://api.openai.com/v1)")
        custom_models = _prompt("  模型 ID（逗号分隔，可选）").strip()
        if custom_models:
            available_models = [m.strip() for m in custom_models.split(",")]
    _validate_api_base(api_base)

    # 步骤 3: API Key
    print(f"\n提供商: {provider}")
    if use_env_key:
        api_key = _KEY_REFERENCE
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            api_key = getpass("API Key (输入不可见): ").strip()
        if not api_key:
            raise _MissingInput("API Key")

    # 步骤 4: 模型选择
    model = _select_model(available_models, provider)

    # 步骤 5: 工作目录
    print()
    default_ws = os.environ.get("ZA_WORKSPACE_DIR") or "./workspace"
    workspace = _prompt("工作目录", default=default_ws)

    # 步骤 6: 生成并写入配置（预览不得回显真实 key）
    print()
    preview = _build_config_yaml(
        provider, "***", "***" if api_base else "", model, workspace
    )
    print("\n即将生成的配置:")
    print("-" * 40)
    print(preview)
    print("-" * 40)

    key_storage = "从 ZA_LLM_API_KEY 读取密钥" if use_env_key else "含明文 API Key，仅本人可读写"
    confirm = _prompt(f"\n保存配置（{key_storage}）? (Y/n)", default="Y").lower()
    if confirm in ("", "y", "yes"):
        _write_config(
            _build_config_yaml(provider, api_key, api_base, model, workspace)
        )
        if use_env_key:
            print("使用环境变量引用，运行时请保持 ZA_LLM_API_KEY 已设置。")
    else:
        print("已取消")


def _select_model(available_models: list[str], provider: str) -> str:
    """模型选择交互.

    Args:
        available_models: 预定义的可用模型列表.
        provider: 提供商标识.

    Returns:
        选中的模型 ID.
    """
    if available_models:
        print(f"\n推荐模型 ({provider}):")
        for i, m in enumerate(available_models, 1):
            print(f"  [{i}] {m}")
        print(f"  [0] 自定义模型 ID")
        choice = _prompt("选择模型", default="1")

        if choice == "0":
            return _prompt("  模型 ID")
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(available_models):
                return available_models[idx]
        except ValueError:
            pass
        return choice
    else:
        return _prompt("模型 ID（如 gpt-4o）")


def _build_config_yaml(
    provider: str,
    api_key: str,
    api_base: str,
    model: str,
    workspace: str,
) -> str:
    """生成 YAML 配置字符串.

    Args:
        provider: 提供商标识.
        api_key: API 密钥.
        api_base: API 基础 URL.
        model: 模型 ID.
        workspace: 工作目录.

    Returns:
        YAML 格式的配置字符串.
    """
    if not provider.strip():
        raise _MissingInput("ZA_LLM_PROVIDER")
    if not model.strip():
        raise _MissingInput("ZA_LLM_MODEL")
    workspace = os.path.expanduser(workspace)
    config = {
        "default_backend": "default",
        "workspace_dir": workspace,
        "memory_dir": os.path.expanduser(os.environ.get("ZA_MEMORY_DIR") or "./memory"),
        "sessions_dir": os.path.expanduser(
            os.environ.get("ZA_SESSIONS_DIR") or os.path.join(workspace, "sessions")
        ),
        "permissions": {"mode": "ask"},
        "llm_backends": {"default": {
            "provider": provider,
            "api_key": api_key,
            "api_base": api_base,
            "model": model,
        }},
    }
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False)


def _write_config(content: str) -> None:
    """Publish a complete configuration only if the destination is still free."""
    config_path = default_config_path()
    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=config_path.parent, delete=False
    )
    try:
        with output:
            output.write(content)
        os.link(output.name, config_path)
    finally:
        os.unlink(output.name)
    print(f"\n配置已保存到: {config_path}")
    print("使用方式: zero-agent")


def _prompt(text: str, default: str = "") -> str:
    """显示提示并读取用户输入.

    Args:
        text: 提示文本.
        default: 默认值.

    Returns:
        用户输入字符串.
    """
    if default:
        return input(f"{text} [{default}]: ") or default
    return input(f"{text}: ")


if __name__ == "__main__":
    raise SystemExit(main())
