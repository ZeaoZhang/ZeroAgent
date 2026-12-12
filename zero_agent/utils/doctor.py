"""Read-only installation checks shared by the CLI and the desktop workbench."""
from __future__ import annotations

import argparse
from importlib.util import find_spec
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import yaml

from zero_agent.core.config import AgentConfig, default_config_path, load_default_config
from zero_agent.core.exceptions import ConfigError
from zero_agent.core.localization import PromptLocalizer
from zero_agent.core.policy import sandbox
from zero_agent.extensions.builtin.channels import config as bots, control
from zero_agent.extensions.mcp_errors import McpError
from zero_agent.extensions.runtime import DEFAULT_EXTENSION_HOME
from zero_agent.reflect import scheduler_state


_CHANNEL_MODULES = {
    'telegram': 'telegram', 'wechat': 'Crypto', 'wecom': 'wecom_aibot_sdk',
    'dingtalk': 'dingtalk_stream', 'feishu': 'lark_oapi', 'qq': 'botpy', 'discord': 'discord',
}


def extension_home(config: AgentConfig) -> Path:
    return Path(config.extensions_home or DEFAULT_EXTENSION_HOME).expanduser().resolve()


def _directory(value: str | None) -> tuple[str, str]:
    """Inspect permissions on an existing path or its closest existing ancestor."""
    if not isinstance(value, str) or not value.strip():
        return 'error', '目录路径不能为空；请检查配置。'
    path = Path(value).expanduser()
    ancestor = path
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK | os.R_OK):
        return 'error', '目录或上级目录不可读写；请检查配置路径和权限。'
    return 'ok', '目录可读写' if path.exists() else '可在首次使用时创建'


def _model(config: AgentConfig) -> tuple[str, str]:
    try:
        config.validate()
    except ConfigError:
        return 'error', '未找到默认模型或备用模型；请检查 default_backend 和 llm_backends。'
    for backend in config.llm_backends.values():
        if not backend.model or not backend.provider:
            return 'error', '缺少模型名或提供商。请运行 zero-agent onboard。'
        try:
            url = urlsplit(backend.api_base or '')
            if backend.api_base and (url.scheme not in {'https', 'http'} or not url.hostname):
                return 'error', '模型服务地址应为 HTTP 或 HTTPS URL。'
        except (ValueError, AttributeError):
            return 'error', '模型服务地址无效。'
        if not backend.api_key and url.hostname not in {'localhost', '127.0.0.1', '::1'}:
            return 'warn', '远程模型未配置 API Key；如无其他认证方式，请运行 zero-agent onboard。'
    return 'ok', f'{len(config.llm_backends)} 个模型后端；未发起网络请求'


def _channels() -> tuple[str, str]:
    try:
        keys = bots.load_keys()
    except (OSError, ValueError):
        return 'error', '渠道配置不可读；请检查 ZA_BOT_CONFIG_PATH。'
    configured = [s for s in control.channel_definitions() if control.channel_is_configured(s, keys)]
    missing = [s.label for s in configured if find_spec(_CHANNEL_MODULES[s.id]) is None]
    if missing:
        return 'warn', f'{"、".join(missing)} 缺少运行依赖，请安装 [bots]。'
    return 'ok', f'{len(configured)} 个渠道配置完整；未连接平台'


def _mcp(home: Path) -> tuple[str, str]:
    from zero_agent.extensions.builtin import mcp_client

    try:
        servers = mcp_client.read_servers(home)
    except McpError:
        return 'error', '无法读取 mcp.json 的 mcpServers。'
    for server in servers.values():
        if not mcp_client.enabled(server):
            continue
        try:
            effective = mcp_client.effective_config(server)
            if mcp_client.transport(effective) == 'stdio' and not mcp_client.stdio_executable(effective):
                return 'warn', '找不到本地 MCP 可执行文件。请检查 command、cwd 和 PATH。'
        except McpError:
            return 'error', '请检查 MCP 配置和所需环境变量。'
    return 'ok', f'{len(servers)} 项配置；连接需显式运行 zero-agent mcp check'


def inspect_installation(*, probe_sandbox: bool = False) -> tuple[AgentConfig | None, list[dict[str, str]]]:
    """Collect diagnostics without exposing secret values or probing unless requested."""
    checks = []

    def add(name, status, detail):
        checks.append({'name': name, 'status': status, 'detail': detail})

    supported = (3, 11) <= sys.version_info[:2] < (3, 14)
    add('python', 'ok' if supported else 'error', f'Python {sys.version.split()[0]}（需要 3.11–3.13）')
    try:
        PromptLocalizer('en')
        PromptLocalizer('zh')
    except ConfigError:
        add('catalogs', 'error', '提示语言包不可用。源码安装请运行 scripts/compile_prompt_catalogs.sh。')
    else:
        add('catalogs', 'ok', '提示语言包可加载')
    if find_spec('aiohttp') is None:
        add('web', 'warn', '浏览器模式需要安装 [ui]。')
    else:
        add('web', 'ok', 'Web2 依赖可用')
    add('channels', *_channels())
    try:
        scheduler_state.load_state()
    except (ValueError, OSError):
        add('scheduler', 'error', '调度账本无法读取。请停止调度并从备份恢复。')
    else:
        add('scheduler', *_directory(str(scheduler_state.scheduler_tasks_dir())))
    try:
        config = load_default_config(seed_mtime=False)
        home = extension_home(config)
    except (OSError, ValueError, TypeError, AttributeError, ConfigError, yaml.YAMLError):
        add('config', 'error', '配置不可用。请检查 YAML、环境变量和模型参数，或运行 zero-agent onboard。')
        return None, checks
    add('config', 'ok', '使用配置文件' if default_config_path().is_file() else '使用环境变量')
    add('model', *_model(config))
    for name in ('workspace', 'memory', 'sessions'):
        add(name, *_directory(getattr(config, name + '_dir')))
    add('extensions', *_directory(str(home)))
    add('mcp', *_mcp(home))
    mode = sandbox.resolve_mode(config)
    available = (
        sandbox.will_apply(config.workspace_dir, mode, config.extra_write_roots)
        if probe_sandbox else sandbox.cached_probe(config.workspace_dir, mode)
    )
    if available is None:
        add('sandbox', 'warn', f'配置模式：{mode}。尚无探测结果；请运行 zero-agent doctor。')
    elif available:
        detail = '进程沙箱可用' if probe_sandbox else f'配置模式：{mode}。上次探测通过。'
        add('sandbox', 'ok', detail)
    elif mode in {'macos', 'linux'}:
        add('sandbox', 'error', f'要求的 {mode} 进程沙箱不可用；代码执行将被拒绝。')
    else:
        add('sandbox', 'warn', '未启用进程沙箱' if mode == 'off' else '自动沙箱不可用，代码执行会降级。')
    if config.permission_mode == 'full':
        add('permissions', 'warn', 'full 模式不执行工具门控。需要审批请改为 ask。')
    else:
        add('permissions', 'ok', '已启用工具门控')
    return config, checks


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='zero-agent doctor', description='只读诊断；不连接服务或加载插件。')
    parser.add_argument('--json', action='store_true', help='以 JSON 输出诊断结果')
    args = parser.parse_args(argv)
    _, checks = inspect_installation(probe_sandbox=True)
    ok = all(row['status'] != 'error' for row in checks)
    if args.json:
        print(json.dumps({'ok': ok, 'checks': checks}, ensure_ascii=False))
    else:
        for row in checks:
            print(f"[{row['status']}] {row['name']}: {row['detail']}")
    return 0 if ok else 1
