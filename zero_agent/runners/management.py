"""Local management commands. None of these require starting an interactive Agent."""
from __future__ import annotations

from importlib import import_module
import sys

from zero_agent.core.exceptions import ConfigError


_COMMANDS = {
    'doctor': 'utils.doctor',
    'onboard': 'utils.configure',
    'service': 'utils.service',
    'backup': 'utils.backup',
    'update': 'utils.upgrade',
    'memory': 'memory.commands',
    'improve': 'evaluation.improve',
    'skills': 'extensions.skill_manager',
    'mcp': 'extensions.builtin.mcp_commands',
}
_SERVICE_ACTIONS = ('start', 'stop', 'restart', 'status', 'logs')
COMMAND_HELP = (
    '管理命令（命令后加 --help 查看参数）:\n'
    '  onboard / doctor                   首次配置、只读诊断\n'
    '  start / stop / restart / status / logs  本机 Web2 服务\n'
    '  backup / restore / update          备份、恢复、版本管理\n'
    '  memory / improve                   记忆版本、整理与评测\n'
    '  skills / mcp                       技能与外部工具管理'
)


def dispatch(argv: list[str]) -> bool:
    if not argv:
        return False
    name, rest = argv[0], argv[1:]
    if name in _SERVICE_ACTIONS:
        name, rest = 'service', argv
    elif name == 'restore':
        name, rest = 'backup', argv
    elif name == 'backup' and (not rest or rest[0] not in {'create', 'restore', '--help', '-h'}):
        rest = ['create', *rest]
    module = _COMMANDS.get(name)
    if module is None:
        return False
    try:
        code = import_module(f'zero_agent.{module}').main(rest)
    except ConfigError:
        print('配置不可用，请运行 zero-agent doctor 定位问题。', file=sys.stderr)
        raise SystemExit(1) from None
    if code:
        raise SystemExit(code)
    return True
