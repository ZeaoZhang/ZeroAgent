"""Operator actions use the same guarded commands as CLI and never run tools on GET."""
import json
import os
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
import pytest

from zero_agent.core.config import load_default_config, reload_config_if_changed
from zero_agent.core.policy import sandbox
from zero_agent.frontends import desktop_bridge
from zero_agent.memory.manager import MemoryManager
from zero_agent.reflect import scheduler_state


@pytest.fixture
def environment(tmp_path, monkeypatch):
    path = tmp_path / 'agent.yaml'
    path.write_text(json.dumps({
        'workspace_dir': 'workspace', 'memory_dir': 'memory', 'sessions_dir': 'sessions',
        'extensions': {'home': str(tmp_path / 'extensions')},
        'llm_backends': {'default': {'model': 'test', 'api_key': 'private-value',
                                    'api_base': 'http://127.0.0.1:1', 'provider': 'openai'}},
    }))
    monkeypatch.setenv('ZA_CONFIG_PATH', str(path))
    monkeypatch.setenv('ZA_BOT_CONFIG_PATH', str(path))
    monkeypatch.setenv('ZA_SCHED_TASKS_DIR', str(tmp_path / 'tasks'))
    monkeypatch.setattr(desktop_bridge._LazyAgentManager, '_instance', None)
    return tmp_path


def application():
    return desktop_bridge.create_app(security=desktop_bridge.BridgeSecurity(
        host='127.0.0.1', port=14168, token='test-bearer', token_explicit=True,
        allowed_origins=frozenset({'http://127.0.0.1:14168'}), allow_remote=False,
    ))


AUTH = {'Authorization': 'Bearer test-bearer'}


@pytest.mark.asyncio
async def test_cannot_undo_another_revision_or_access_history_anonymously(environment):
    manager = MemoryManager(str(environment / 'memory'), str(environment / 'workspace'))
    manager.init_memory()
    manager.write_user_profile('first profile')
    manager.write_user_profile('second profile')
    async with TestClient(TestServer(application())) as client:
        assert (await client.get('/workbench')).status == 401
        assert (await client.post('/workbench/action', json={'action': 'undo'})).status == 401
        resp = await client.get('/workbench', headers=AUTH)
        assert resp.status == 200 and resp.headers['Cache-Control'] == 'no-store'
        data = await resp.json()
        change = next(row for row in data['memory'] if 'second profile' in (row['after'] or ''))
        manager.write_user_profile('later edit')
        action = {'action': 'undo', 'id': change['id']}
        assert (await client.post('/workbench/action', json=action, headers=AUTH)).status == 409
        assert manager.read_user_profile().strip() == 'later edit'
        data = await (await client.get('/workbench', headers=AUTH)).json()
        latest = next(row for row in data['memory'] if 'later edit' in (row['after'] or ''))
        action['id'] = latest['id']
        response = await client.post('/workbench/action', json=action, headers=AUTH)
        assert response.status == 200 and manager.read_user_profile().strip() == 'second profile'


@pytest.mark.asyncio
async def test_workbench_uses_only_passive_extension_metadata(environment):
    home = environment / 'extensions'
    skill = home / 'skills' / 'demo'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('---\nname: demo\ndescription: sample\n---\nExample')
    (home / 'mcp.json').write_text(json.dumps({'mcpServers': {
        'internal': {'command': 'do-not-launch', 'env': {'TOKEN': 'sensitive-marker'}}
    }}))
    scheduler_state.save_state({'tasks': {}, 'runs': {'r1': {
        'run_id': 'r1', 'name': 'report', 'started_at': 1, 'delivery_status': 'unknown',
        'status': 'success', 'verification': 'verified', 'delivery_attempts': 1,
    }}})
    async with TestClient(TestServer(application())) as client:
        response = await client.get('/workbench', headers=AUTH)
        assert 'private-value' not in await response.text()
        assert 'sensitive-marker' not in await response.text()
        data = await response.json()
        assert data['runs'][0]['run_id'] == 'r1'
        assert data['skills'][0]['name'] == 'demo' and data['skills'][0]['enabled']
        assert data['mcp'][0]['name'] == 'internal'
        assert any(row['name'] == 'model' and row['status'] == 'ok' for row in data['diagnostics'])
        for body in ({'action': 'skill', 'name': 'demo', 'enabled': 'false'},
                     {'action': 'organize', 'apply': 'false'}, {'action': 'install'},
                     {'action': 'resolve', 'run_id': 'r1', 'decision': 'maybe'}):
            response = await client.post('/workbench/action', json=body, headers=AUTH)
            assert response.status == 400
        toggle = {'action': 'skill', 'name': 'demo', 'enabled': False}
        assert (await client.post('/workbench/action', json=toggle, headers=AUTH)).status == 200
        updated = await (await client.get('/workbench', headers=AUTH)).json()
        assert updated['skills'][0]['enabled'] is False
        resolve = {
            'action': 'resolve', 'run_id': 'r1', 'decision': 'sent',
            'expected_attempt': updated['runs'][0]['delivery_attempts'],
        }
        assert (await client.post('/workbench/action', json=resolve, headers=AUTH)).status == 200
        assert (await client.post('/workbench/action', json=resolve, headers=AUTH)).status == 409
        preview = await client.post('/workbench/action', json={'action':'organize', 'apply':False}, headers=AUTH)
        assert preview.status == 200 and isinstance((await preview.json())['result'], dict)


@pytest.mark.asyncio
@pytest.mark.parametrize('name', [' demo ', '  '])
async def test_workbench_toggles_the_exact_skill_id(environment, name):
    skills = environment / 'extensions' / 'skills'
    for skill_name in ('demo', name):
        directory = skills / skill_name
        directory.mkdir(parents=True)
        (directory / 'SKILL.md').write_text('---\nname: sample\ndescription: sample\n---\nExample')

    async with TestClient(TestServer(application())) as client:
        report = await (await client.get('/workbench', headers=AUTH)).json()
        listed_name = next(row['name'] for row in report['skills'] if row['name'] == name)
        toggle = {'action': 'skill', 'name': listed_name, 'enabled': False}
        response = await client.post('/workbench/action', json=toggle, headers=AUTH)
        assert response.status == 200
        updated = await (await client.get('/workbench', headers=AUTH)).json()
        assert {row['name']: row['enabled'] for row in updated['skills']} == {name: False, 'demo': True}


@pytest.mark.asyncio
async def test_missing_explicit_config_rejects_memory_mutations(environment, monkeypatch):
    fallback = environment / 'default-memory'
    manager = MemoryManager(str(fallback), str(environment / 'workspace'))
    manager.init_memory()
    original = '- tea\n- tea\n'
    manager.write_user_profile(original)
    change_id = manager.history()[0]['id']
    monkeypatch.setenv('ZA_MEMORY_DIR', str(fallback))
    (environment / 'agent.yaml').unlink()

    async with TestClient(TestServer(application())) as client:
        for action in ({'action': 'undo', 'id': change_id}, {'action': 'organize', 'apply': True}):
            response = await client.post('/workbench/action', json=action, headers=AUTH)
            assert response.status == 400
            assert manager.read_user_profile() == original


@pytest.mark.asyncio
async def test_invalid_model_metadata_leaves_memory_and_scheduler_inbox_available(environment, monkeypatch):
    monkeypatch.setattr('locale.getlocale', lambda: ('en_US', 'UTF-8'))
    path = environment / 'agent.yaml'
    config = json.loads(path.read_text())
    config['llm_backends']['default']['model'] = None
    config['language'] = 'auto'
    path.write_text(json.dumps(config))
    manager = MemoryManager(str(environment / 'memory'), str(environment / 'workspace'))
    manager.init_memory()
    manager.write_user_profile('journaled profile')
    scheduler_state.save_state({
        'tasks': {'report': {'last_status': 'waiting', 'run_id': 'r2', 'wait_id': 'w2'}},
        'runs': {},
    })

    async with TestClient(TestServer(application())) as client:
        response = await client.get('/workbench', headers=AUTH)
        assert response.status == 200
        report = await response.json()
        assert report['waiting'][0]['wait_id'] == 'w2'
        assert report['memory'][0]['after'].strip() == 'journaled profile'
        assert any(row['name'] == 'model' and row['status'] == 'error' for row in report['diagnostics'])


@pytest.mark.asyncio
async def test_invalid_mcp_keeps_other_panels_available(environment):
    home = environment / 'extensions'
    home.mkdir(exist_ok=True)
    (home / 'mcp.json').write_text('{"mcpServers":invalid-data')
    async with TestClient(TestServer(application())) as client:
        response = await client.get('/workbench', headers=AUTH)
        assert response.status == 200
        assert 'invalid-data' not in await response.text()
        report = await response.json()
        assert report['mcp'] == []
        assert any(row['name'] == 'mcp' and row['status'] == 'error' for row in report['diagnostics'])
        assert any(row['name'] == 'model' and row['status'] == 'ok' for row in report['diagnostics'])


@pytest.mark.asyncio
async def test_waiting_reply_and_older_active_run_issues_remain_actionable(environment):
    unknown = dict(name='weekly', run_id='old', started_at=1, delivery_status='unknown',
                   delivery_attempts=1, status='success', verification='verified')
    blocked = dict(unknown, name='monthly', run_id='blocked', delivery_status='blocked')
    recent = {str(i): dict(unknown, run_id=str(i), started_at=i, delivery_status='sent')
              for i in range(2, 27)}
    scheduler_state.save_state({
        'tasks': {
            'report': {'last_status': 'waiting', 'run_id': 'r2', 'wait_id': 'w2',
                       'waiting': {'question': 'Format?', 'candidates': ['CSV']}},
            'monthly': {'last_status': 'success', 'run_id': 'blocked'},
        },
        'runs': {'old': unknown, 'blocked': blocked, **recent},
    })
    async with TestClient(TestServer(application())) as client:
        data = await (await client.get('/workbench', headers=AUTH)).json()
        assert data['waiting'][0]['question'] == 'Format?'
        assert any(run['run_id'] == 'old' for run in data['runs'])
        current = next(run for run in data['runs'] if run['run_id'] == 'blocked')
        assert current['is_current'] and current['delivery_status'] == 'blocked'
        post = lambda **body: client.post('/workbench/action', headers=AUTH, json=dict(action='reply', **body))
        assert (await post(wait_id='r2', answer='CSV')).status == 409
        assert (await post(wait_id='w2', answer='')).status == 400
        assert (await post(wait_id='w2', answer='CSV')).status == 200
        assert (await post(wait_id='w2', answer='TXT')).status == 409
        data = await (await client.get('/workbench', headers=AUTH)).json()
        assert data['waiting'][0]['pending_reply'] is True


@pytest.mark.asyncio
async def test_scheduler_actions_survive_invalid_config_and_require_a_reviewed_attempt(environment):
    run_id = 'scheduled report  1'
    scheduler_state.save_state({
        'tasks': {'report': {'last_status': 'waiting', 'run_id': 'r2', 'wait_id': 'w2'}},
        'runs': {run_id: {'name': 'weekly', 'run_id': run_id, 'started_at': 1,
                          'status': 'success', 'verification': 'verified',
                          'delivery_status': 'unknown', 'delivery_attempts': 2}},
    })
    (environment / 'agent.yaml').write_text('llm_backends: [')
    async with TestClient(TestServer(application())) as client:
        data = await (await client.get('/workbench', headers=AUTH)).json()
        assert data['waiting'][0]['wait_id'] == 'w2'
        assert data['runs'][0]['run_id'] == run_id
        post = lambda **body: client.post('/workbench/action', headers=AUTH, json=body)
        assert (await post(action='reply', wait_id='w2', answer='CSV')).status == 200
        resolve = {'action': 'resolve', 'run_id': run_id, 'decision': 'sent'}
        assert (await post(**resolve)).status == 400
        assert (await post(**resolve, expected_attempt=True)).status == 400
        assert (await post(**resolve, expected_attempt=1)).status == 409
        reviewed_attempt = data['runs'][0]['delivery_attempts']
        assert (await post(**resolve, expected_attempt=reviewed_attempt)).status == 200


@pytest.mark.asyncio
async def test_workbench_leaves_a_pending_config_reload_unapplied(environment):
    path = environment / 'agent.yaml'
    loaded = load_default_config()
    before = path.stat().st_mtime_ns
    config = json.loads(path.read_text())
    config['llm_backends']['default']['model'] = 'updated'
    path.write_text(json.dumps(config))
    os.utime(path, ns=(before, before + 2_000_000_000))
    async with TestClient(TestServer(application())) as client:
        assert (await client.get('/workbench', headers=AUTH)).status == 200
        pending = reload_config_if_changed(str(path))
        assert pending and pending.llm_backends['default'].model == 'updated'
        assert loaded.llm_backends['default'].model == 'test'
        preview = await client.post('/workbench/action', headers=AUTH, json={'action': 'organize', 'apply': False})
        assert preview.status == 200
        assert reload_config_if_changed(str(path)) is not None


@pytest.mark.asyncio
async def test_workbench_browsing_does_not_observe_external_memory_edits(environment):
    manager = MemoryManager(str(environment / 'memory'), str(environment / 'workspace'))
    manager.init_memory()
    manager.write_user_profile('journaled profile')
    Path(manager.profile_path).write_text('external profile')
    async with TestClient(TestServer(application())) as client:
        report = await (await client.get('/workbench', headers=AUTH)).json()
        assert report['memory'][0]['after'].strip() == 'journaled profile'
    assert manager.history()[0]['after'].strip() == 'external profile'


@pytest.mark.asyncio
async def test_workbench_exposes_scheduler_read_failures(environment):
    ledger = scheduler_state.state_path()
    ledger.parent.mkdir()
    ledger.write_text('invalid ledger data')
    async with TestClient(TestServer(application())) as client:
        response = await client.get('/workbench', headers=AUTH)
        assert response.status == 200
        report = await response.json()
        failed = {item['name'] for item in report['diagnostics'] if item['status'] == 'error'}
        assert {'runs', 'waiting'} <= failed
        assert 'invalid ledger data' not in await response.text()


@pytest.mark.asyncio
async def test_workbench_does_not_trigger_sandbox_probes(environment, monkeypatch):
    probes = []
    monkeypatch.setattr(sandbox, 'will_apply', lambda *args: probes.append(args) or True)
    async with TestClient(TestServer(application())) as client:
        report = await (await client.get('/workbench', headers=AUTH)).json()
        assert any(row['name'] == 'sandbox' for row in report['diagnostics'])
        assert not probes
