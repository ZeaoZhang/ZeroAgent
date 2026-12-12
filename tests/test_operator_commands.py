"""Smoke the real installed CLI dispatch without instantiating an agent."""
from __future__ import annotations

import json

import pytest

from zero_agent.core.policy import sandbox
from zero_agent.runners import cli


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    cfg = tmp_path / 'config.yaml'
    cfg.write_text(json.dumps({
        'extensions': {'home': str(tmp_path / 'home'), 'sandbox': 'off'},
        'llm_backends': {'default': {'provider': 'openai', 'model': 'local',
                                    'api_base': 'http://127.0.0.1:1', 'api_key': 'never-print-me'}},
    }))
    monkeypatch.setenv('ZA_CONFIG_PATH', str(cfg))
    monkeypatch.setenv('ZA_BOT_CONFIG_PATH', str(cfg))
    monkeypatch.setenv('ZA_SCHED_TASKS_DIR', str(tmp_path / 'schedule'))
    monkeypatch.setenv('HOME', str(tmp_path))
    return cfg


def test_offline_diagnosis_is_read_only_and_never_launches_plugins(isolated, capsys):
    home = isolated.parent / 'home'
    plugins = home / 'extensions'
    plugins.mkdir(parents=True)
    marker = home / 'unexpected'
    (plugins / 'unsafe.py').write_text(f'from pathlib import Path\nPath({str(marker)!r}).touch()')
    (home / 'mcp.json').write_text(json.dumps({'mcpServers': {'echo': {
        'command': 'uninstalled-command-test', 'env': {'AUTH': 'private-credential'},
    }}}))
    before = set(isolated.parent.rglob('*'))
    cli.main(['doctor', '--json'])
    output = capsys.readouterr()
    assert 'never-print-me' not in output.out + output.err
    assert 'private-credential' not in output.out + output.err
    result = json.loads(output.out)
    assert result['ok']
    items = {row['name']: row for row in result['checks']}
    assert items['model']['status'] == 'ok'
    assert items['sandbox']['status'] == 'warn'
    assert items['mcp']['status'] == 'warn'
    assert set(isolated.parent.rglob('*')) == before


def test_doctor_malformed_config_is_actionable_without_yaml_or_secret_dump(isolated, capsys):
    isolated.write_text('llm_backends: [ api_key: never-print-this')
    with pytest.raises(SystemExit) as exc:
        cli.main(['doctor', '--json'])
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert 'never-print' not in output.out + output.err
    result = json.loads(output.out)
    assert not result['ok']
    assert any(row['name'] == 'config' and row['status'] == 'error' for row in result['checks'])


def test_doctor_rejects_missing_backend_and_unwritable_target(isolated, capsys):
    config = json.loads(isolated.read_text())
    config['default_backend'] = 'unknown'
    config['memory_dir'] = str(isolated / 'wrong')
    isolated.write_text(json.dumps(config))
    with pytest.raises(SystemExit) as exc:
        cli.main(['doctor', '--json'])
    assert exc.value.code == 1
    failed = {item['name'] for item in json.loads(capsys.readouterr().out)['checks'] if item['status'] == 'error'}
    assert {'model', 'memory'} <= failed


def test_doctor_reports_empty_directory_fields_individually(isolated, capsys):
    config = json.loads(isolated.read_text())
    config.update(workspace_dir=None, memory_dir='', sessions_dir=None)
    isolated.write_text(json.dumps(config))
    with pytest.raises(SystemExit) as exc:
        cli.main(['doctor', '--json'])
    assert exc.value.code == 1
    failed = {item['name'] for item in json.loads(capsys.readouterr().out)['checks'] if item['status'] == 'error'}
    assert {'workspace', 'memory', 'sessions'} <= failed


def test_doctor_checks_the_effective_mcp_command_without_running_it(isolated, monkeypatch, capsys):
    home = isolated.parent / 'home'
    home.mkdir()
    bin_dir = isolated.parent / 'custom-bin'
    bin_dir.mkdir()
    command = bin_dir / 'local-probe'
    marker = home / 'unexpected'
    command.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    command.chmod(0o700)
    monkeypatch.setenv('DOCTOR_MCP_COMMAND', command.name)
    (home / 'mcp.json').write_text(json.dumps({'mcpServers': {
        'relative': {'command': './local-probe', 'cwd': str(bin_dir)},
        'search-path': {'command': '${DOCTOR_MCP_COMMAND}', 'env': {'PATH': str(bin_dir)}},
    }}))
    cli.main(['doctor', '--json'])
    report = json.loads(capsys.readouterr().out)
    assert next(item['status'] for item in report['checks'] if item['name'] == 'mcp') == 'ok'
    assert not marker.exists()


def test_doctor_explicitly_probes_the_configured_sandbox(isolated, monkeypatch, capsys):
    config = json.loads(isolated.read_text())
    config['extensions']['sandbox'] = 'auto'
    isolated.write_text(json.dumps(config))
    monkeypatch.setattr(sandbox, 'will_apply', lambda *args: True)
    cli.main(['doctor', '--json'])
    report = json.loads(capsys.readouterr().out)
    assert next(item['status'] for item in report['checks'] if item['name'] == 'sandbox') == 'ok'


def test_maintenance_does_not_require_an_active_model(isolated, capsys):
    isolated.unlink()
    cli.main(['skills', 'list'])
    assert not (isolated.parent / 'workspace').exists()
    cli.main(['mcp', 'list'])
    assert not (isolated.parent / 'memory').exists()
    assert 'Traceback' not in capsys.readouterr().err
