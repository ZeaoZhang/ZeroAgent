"""Authenticated local workbench operations. Never execute plugins during discovery."""
from __future__ import annotations

import sqlite3

import yaml

from zero_agent.core.config import AgentConfig, load_default_config
from zero_agent.core.exceptions import ConfigError
from zero_agent.extensions import skill_manager
from zero_agent.extensions.builtin import mcp_commands
from zero_agent.extensions.mcp_errors import McpError
from zero_agent.memory.manager import MemoryManager
from zero_agent.reflect import scheduler_state
from zero_agent.utils.doctor import extension_home, inspect_installation


def _memory(config: AgentConfig) -> MemoryManager:
    if not all(isinstance(path, str) and path.strip() for path in (config.memory_dir, config.workspace_dir)):
        raise ValueError('Memory and workspace directories must be configured')
    return MemoryManager(config.memory_dir, config.workspace_dir)


def snapshot() -> dict:
    config, checks = inspect_installation()
    result = {'ok': True, 'diagnostics': checks, 'runs': [], 'memory': [], 'skills': [], 'mcp': []}
    result['waiting'] = []

    def load(section, read):
        try:
            result[section] = read()
        except (ValueError, OSError, sqlite3.Error, McpError):
            # One malformed store should not hide the remaining diagnoses.
            if not any(item['name'] == section and item['status'] == 'error' for item in checks):
                checks.append({'name': section, 'status': 'error', 'detail': '读取失败，请检查配置和文件权限。'})

    load('waiting', scheduler_state.list_waiting)
    load('runs', lambda: scheduler_state.list_runs(include_unresolved=True))
    if config is not None:
        home = extension_home(config)
        load('memory', lambda: _memory(config).history(limit=50, observe=False))
        load('skills', lambda: skill_manager.inventory(home))
        load('mcp', lambda: mcp_commands.inventory(home))
    return result


class Conflict(ValueError):
    """An action targeted a version or scheduler attempt that is no longer current."""


def _text(data: dict, key: str, *, strip: bool = True) -> str:
    value = data.get(key)
    if isinstance(value, str):
        value = value.strip() if strip else value
        if value:
            return value
    raise ValueError('Missing field')


def _flag(data: dict, key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ValueError('Expected a boolean')
    return value


def _load_config() -> AgentConfig:
    try:
        return load_default_config(seed_mtime=False, require_explicit=True)
    except (ConfigError, OSError, yaml.YAMLError, TypeError, AttributeError) as exc:
        raise ValueError('Invalid configuration') from exc


def apply_action(data: dict) -> dict:
    action = data.get('action')
    if action == 'reply':
        wait_id = _text(data, 'wait_id')
        answer = _text(data, 'answer')
        pending = next((row for row in scheduler_state.list_waiting() if row['wait_id'] == wait_id), None)
        if pending is None or not scheduler_state.submit_reply(
            pending['name'], answer, run_id=pending['run_id'], wait_id=wait_id,
        )[0]:
            raise Conflict('此问题已变化或已有答复，请刷新后核对。')
        return {'ok': True, 'message': '答复已排队，等待调度器继续。', 'result': {}}
    if action == 'resolve':
        decision = _text(data, 'decision')
        attempt = data.get('expected_attempt')
        if decision not in ('sent', 'unsent') or type(attempt) is not int or attempt < 1:
            raise ValueError('Invalid delivery decision or attempt')
        ok, _ = scheduler_state.resolve_delivery(
            _text(data, 'run_id', strip=False), decision, expected_attempt=attempt,
        )
        if not ok:
            raise Conflict('投递状态已变更或已有待处理的决定，请刷新。')
        return {'ok': True, 'message': '已提交核对结果，下次调度检查时生效。', 'result': {}}
    result = {}
    if action == 'undo':
        change_id = _text(data, 'id')
        memory = _memory(_load_config())
        try:
            memory.undo(change_id)
        except ValueError as exc:
            raise Conflict('该记忆已更改或不能撤销，请刷新后查看最新版本。') from exc
        message = '已撤销该次记忆更改。'
    elif action == 'organize':
        apply = _flag(data, 'apply')
        result = _memory(_load_config()).organize(dry_run=not apply)
        message = '记忆整理已完成。' if apply else '整理预览，尚未写入。'
    elif action == 'skill':
        enabled = _flag(data, 'enabled')
        name = _text(data, 'name', strip=False)
        skill_manager.set_enabled(extension_home(_load_config()), name, enabled)
        message = '技能已启用。' if enabled else '技能已停用。'
    else:
        raise ValueError('Unsupported workbench action')
    return {'ok': True, 'message': message, 'result': result}
