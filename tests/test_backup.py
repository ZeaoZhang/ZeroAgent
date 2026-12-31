"""Local backup/restore through the CLI, never through the live workspace."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import zipfile
from contextlib import closing

import pytest
import yaml

from zero_agent.frontends.session_store import SessionStore
from zero_agent.reflect.scheduler_state import decision_path, list_runs, resolve_delivery
from zero_agent.utils import backup


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('HOME', str(tmp_path))
    if os.name == 'nt':
        monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('ZA_CONFIG_PATH', str(tmp_path / 'config.yaml'))
    monkeypatch.setenv('ZA_SCHED_TASKS_DIR', str(tmp_path / 'tasks'))
    for directory in ('notes/sops', 'chats/checkpoints', 'tasks/replies', 'home/mcp-oauth'):
        (tmp_path / directory).mkdir(parents=True)
    config = {
        'memory_dir': 'notes', 'sessions_dir': 'chats', 'language': 'en',
        'extensions': {'home': str(tmp_path / 'home')},
        'bots': {'tg_bot_token': 'private-bot'},
        'llm_backends': {'default': {
            'provider': 'test', 'model': 'offline', 'api_key': 'private-key',
            'api_base': 'https://private-url@localhost',
            'extra_headers': {'X-Test': 'private-header'},
            'litellm_settings': {'credentials': 'private-settings'},
        }},
    }
    (tmp_path / 'config.yaml').write_text(json.dumps(config))
    (tmp_path / 'notes/user_profile.md').write_text('Hello')
    (tmp_path / 'notes/sops/steps.md').write_text('Steps')
    (tmp_path / 'chats/model_responses_100.txt').write_text('Answer')
    (tmp_path / 'chats/checkpoints/cli.json').write_text('{"session_id":"cli"}')
    (tmp_path / 'tasks/.state.json').write_text('{"tasks":{}}')
    (tmp_path / 'tasks/replies/t.json').write_text('{"text":"yes"}')
    (tmp_path / 'home/mcp-oauth/server.json').write_text('private-oauth')
    (tmp_path / 'notes/.env').write_text('private-env')
    (tmp_path / 'chats/token.json').write_text('private-token')
    return tmp_path


def test_private_zip_captures_durable_state_including_uncheckpointed_wal(site, capsys):
    archive = site / 'data.zip'
    with closing(sqlite3.connect(site / 'chats/sessions.sqlite3')) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE messages(value TEXT)')
        db.execute("INSERT INTO messages VALUES('last turn')")
        db.commit()
        assert backup.main(['create', str(archive)]) == 0
    if os.name == 'posix':
        assert archive.stat().st_mode & 0o077 == 0
    with zipfile.ZipFile(archive) as z:
        assert z.read('memory/user_profile.md') == b'Hello'
        assert z.read('memory/sops/steps.md') == b'Steps'
        assert z.read('sessions/model_responses_100.txt') == b'Answer'
        assert 'sessions/checkpoints/cli.json' in z.namelist()
        assert 'scheduler/.state.json' in z.namelist()
        assert 'scheduler/replies/t.json' in z.namelist()
        assert yaml.safe_load(z.read('config.yaml'))['language'] == 'en'
        assert all(b'private-' not in z.read(name) for name in z.namelist())
        (site / 'check.db').write_bytes(z.read('sessions/sessions.sqlite3'))
    with closing(sqlite3.connect(site / 'check.db')) as restored:
        assert restored.execute('SELECT value FROM messages').fetchone() == ('last turn',)
    before = archive.read_bytes()
    assert backup.main(['create', str(archive)]) != 0
    assert archive.read_bytes() == before
    result = capsys.readouterr()
    assert 'private-' not in result.out + result.err


def test_stopped_web2_wal_database_can_be_restored_immediately_after_backup(site):
    path = site / 'chats/sessions.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        db.execute("CREATE TABLE messages AS SELECT 'original' AS body")
    assert backup.main(['create', 'offline.zip']) == 0
    assert backup.main(['restore', 'offline.zip']) == 0
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE messages SET body='later'")
        db.commit()
    assert backup.main(['restore', 'offline.zip', '--apply']) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT body FROM messages').fetchone() == ('original',)


def test_preview_and_restore_use_current_roots_preserving_credentials_and_unrelated_files(site, capsys):
    assert backup.main(['create', 'data.zip']) == 0
    config = site / 'config.yaml'
    current = json.loads(config.read_text())
    current.update(language='zh', memory_dir='moved')
    current['llm_backends']['default']['api_key'] = 'private-current'
    config.write_text(json.dumps(current))
    (site / 'moved').mkdir()
    (site / 'moved/extra.txt').write_text('keep')
    (site / 'notes/user_profile.md').write_text('left behind')
    (site / 'tasks/.state.json').unlink()
    (site / 'chats/model_responses_100.txt').write_text('overwritten')
    assert backup.main(['restore', 'data.zip']) == 0
    preview = capsys.readouterr().out
    assert '--apply' in preview
    for path in (config, site / 'moved', site / 'chats', site / 'tasks'):
        assert str(path.resolve()) in preview
    assert str((site / 'notes').resolve()) not in preview
    assert not (site / 'moved/user_profile.md').exists()
    assert not (site / 'tasks/.state.json').exists()
    assert backup.main(['restore', 'data.zip', '--apply']) == 0
    assert (site / 'moved/user_profile.md').read_text() == 'Hello'
    assert (site / 'moved/extra.txt').read_text() == 'keep'
    assert (site / 'notes/user_profile.md').read_text() == 'left behind'
    assert (site / 'tasks/.state.json').is_file()
    assert (site / 'chats/model_responses_100.txt').read_text() == 'Answer'
    restored = yaml.safe_load(config.read_text())
    assert restored['memory_dir'] == 'moved' and restored['language'] == 'en'
    assert restored['llm_backends']['default']['api_key'] == 'private-current'
    assert restored['bots'] == current['bots']


def test_config_secrets_require_opt_in_at_both_ends(site, capsys):
    assert backup.main(['create', 'sensitive.zip', '--include-secrets']) == 0
    config = site / 'config.yaml'
    config.write_text(config.read_text().replace('private-key', 'private-current'))
    args = ['restore', 'sensitive.zip', '--apply']
    assert backup.main(args) != 0
    assert 'private-current' in config.read_text()
    assert backup.main([*args, '--include-secrets']) == 0
    assert 'private-key' in config.read_text()
    with zipfile.ZipFile('sensitive.zip') as z:
        assert all(b'private-oauth' not in z.read(name) for name in z.namelist())
    result = capsys.readouterr()
    assert 'private-' not in result.out + result.err


@pytest.mark.parametrize('attack', ['traversal', 'bad-hash', 'link', 'invalid-state'])
def test_invalid_archive_never_partially_restores_even_with_rewritten_manifest(site, attack):
    import stat

    assert backup.main(['create', 'good.zip']) == 0
    with zipfile.ZipFile('good.zip') as src:
        members = {n: src.read(n) for n in src.namelist()}
    manifest = json.loads(members.pop('manifest.json'))
    if attack == 'traversal':
        name = 'memory/sops/../../escape.md'
        members[name] = b'outside'
    elif attack == 'invalid-state':
        name = 'scheduler/.state.json'
        members[name] = b'{}'
    elif attack == 'link':
        name = 'memory/sops/steps.md'
    else:
        name = 'sessions/model_responses_100.txt'
        members[name] = b'tampered'
    if attack != 'bad-hash':
        manifest['sha256'][name] = hashlib.sha256(members[name]).hexdigest()
    with zipfile.ZipFile('bad.zip', 'w') as dst:
        for key, data in members.items():
            info = zipfile.ZipInfo(key)
            if attack == 'link' and key == name:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            dst.writestr(info, data)
        dst.writestr('manifest.json', json.dumps(manifest))
    profile = site / 'notes/user_profile.md'
    profile.write_text('unchanged')
    assert backup.main(['restore', 'bad.zip', '--apply']) != 0
    assert profile.read_text() == 'unchanged'
    assert not (site / 'escape.md').exists()


def test_restore_rejects_symlinked_destination_and_create_rejects_linked_sources(site):
    assert backup.main(['create', 'safe.zip']) == 0
    (site / 'notes/sops').rename(site / 'outside')
    (site / 'outside/steps.md').write_text('must not change')
    (site / 'notes/sops').symlink_to(site / 'outside', target_is_directory=True)
    assert backup.main(['restore', 'safe.zip', '--apply']) != 0
    assert (site / 'outside/steps.md').read_text() == 'must not change'
    (site / 'notes/user_profile.md').unlink()
    (site / 'notes/user_profile.md').symlink_to(site / 'config.yaml')
    assert backup.main(['create', 'bad.zip']) != 0
    assert not (site / 'bad.zip').exists()


def test_restore_recovers_if_late_atomic_replace_fails(site, monkeypatch):
    assert backup.main(['create', 'data.zip']) == 0
    a = site / 'notes/user_profile.md'
    b = site / 'chats/model_responses_100.txt'
    a.write_text('new profile')
    b.write_text('new session')
    replace = os.replace
    seen = []

    def fail_second(src, dst):
        if dst in (a, b):
            seen.append(dst)
            if len(seen) == 2:
                raise OSError('disk full')
        return replace(src, dst)

    monkeypatch.setattr(os, 'replace', fail_second)
    assert backup.main(['restore', 'data.zip', '--apply']) != 0
    assert a.read_text() == 'new profile' and b.read_text() == 'new session'


def test_apply_requires_the_exclusive_service_lock(site):
    from zero_agent.utils.service import offline

    assert backup.main(['create', 'safe.zip']) == 0
    profile = site / 'notes/user_profile.md'
    profile.write_text('live')
    with offline(site / 'home'):
        assert backup.main(['restore', 'safe.zip', '--apply']) != 0
    assert profile.read_text() == 'live'


def test_archive_never_includes_a_linked_oauth_directory_as_scheduler_data(site):
    (site / 'tasks').rename(site / 'unlinked')
    (site / 'tasks').symlink_to(site / 'home/mcp-oauth', target_is_directory=True)
    assert backup.main(['create', 'unsafe.zip']) != 0
    assert not (site / 'unsafe.zip').exists()


def test_restore_will_not_attach_an_existing_wal_to_a_different_database(site):
    path = site / 'notes/preferences.db'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE preferences(value TEXT)')
    assert backup.main(['create', 'safe.zip']) == 0
    (site / 'notes/preferences.db-wal').write_bytes(b'active')
    before = path.read_bytes()
    assert backup.main(['restore', 'safe.zip', '--apply']) != 0
    assert (site / 'notes/preferences.db-wal').read_bytes() == b'active'
    assert path.read_bytes() == before


def test_restore_public_backup_into_config_directory_and_keep_ask(site, monkeypatch):
    config = site / 'config.yaml'
    source = json.loads(config.read_text())
    source['permissions'] = {'mode': 'ASK'}
    config.write_text(json.dumps(source))
    assert backup.main(['create', 'safe.zip']) == 0

    target = site / 'receiver/config.yaml'
    monkeypatch.setenv('ZA_CONFIG_PATH', str(target))
    for name in ('ZA_MEMORY_DIR', 'ZA_SESSIONS_DIR', 'ZA_WORKSPACE_DIR', 'ZA_PERMISSION_MODE'):
        monkeypatch.delenv(name, raising=False)
    assert backup.main(['restore', 'safe.zip']) == 0
    assert not target.parent.exists()
    assert backup.main(['restore', 'safe.zip', '--apply']) == 0
    assert (target.parent / 'memory/user_profile.md').read_text() == 'Hello'
    assert (target.parent / 'workspace/sessions/model_responses_100.txt').read_text() == 'Answer'
    assert yaml.safe_load(target.read_text())['permissions'] == {'mode': 'ask'}
    assert not (site / 'memory').exists()


def test_backup_and_restore_work_while_model_credential_is_unavailable(site, monkeypatch):
    monkeypatch.delenv('MISSING_BACKUP_TEST_CREDENTIAL', raising=False)
    config = site / 'config.yaml'
    local = json.loads(config.read_text())
    local['llm_backends']['default']['api_key'] = '${MISSING_BACKUP_TEST_CREDENTIAL}'
    config.write_text(json.dumps(local))
    assert backup.main(['create', 'safe.zip']) == 0

    profile = site / 'notes/user_profile.md'
    profile.write_text('new profile')
    local['permissions'] = {'mode': 'ask'}
    config.write_text(json.dumps(local))
    assert backup.main(['restore', 'safe.zip', '--apply']) == 0
    restored = yaml.safe_load(config.read_text())
    assert restored['permissions']['mode'] == 'ask'
    assert restored['llm_backends']['default']['api_key'] == '${MISSING_BACKUP_TEST_CREDENTIAL}'
    assert profile.read_text() == 'Hello'


def test_recover_from_unreadable_config_after_moving_it_aside(site, capsys):
    assert backup.main(['create', 'safe.zip']) == 0
    config = site / 'config.yaml'
    config.write_text('llm_backends: [')
    assert backup.main(['restore', 'safe.zip', '--apply']) != 0
    assert 'move the damaged configuration aside' in capsys.readouterr().err.lower()
    assert config.read_text() == 'llm_backends: ['
    config.rename(site / 'damaged.yaml')
    assert backup.main(['restore', 'safe.zip', '--apply']) == 0
    assert (site / 'memory/user_profile.md').read_text() == 'Hello'


def test_restore_refuses_to_drop_terminal_state_for_retained_task(site, capsys):
    assert backup.main(['create', 'older.zip']) == 0
    (site / 'tasks/new-task.json').write_text('{"enabled":true}')
    ledger = site / 'tasks/.state.json'
    current = '{"tasks":{"new-task":{"last_status":"success","run_id":"completed"}}}'
    ledger.write_text(current)
    profile = site / 'notes/user_profile.md'
    profile.write_text('current profile')
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'older.zip', *flags]) != 0
        assert 'new-task' in capsys.readouterr().err
    assert ledger.read_text() == current
    assert profile.read_text() == 'current profile'


def test_restore_rebases_default_session_cwd_and_flags_custom_directory(site, capsys):
    config = site / 'config.yaml'
    local = json.loads(config.read_text())
    local.update(workspace_dir='old-project')
    config.write_text(json.dumps(local))
    old_workspace = site / 'old-project'
    custom = site / 'old-project-other'
    original = SessionStore(site / 'chats/sessions.sqlite3')
    original.initialize()
    original.persist_session({'id': 'default', 'cwd': str(old_workspace)}, [])
    original.persist_session({'id': 'custom', 'cwd': str(custom)}, [])
    assert backup.main(['create', 'safe.zip']) == 0

    local.update(workspace_dir='new-project', sessions_dir='new-sessions')
    config.write_text(json.dumps(local))
    assert backup.main(['restore', 'safe.zip']) == 0
    assert 'custom working director' in capsys.readouterr().out.lower()
    assert not (site / 'new-sessions').exists()
    assert not (site / 'new-project').exists()
    assert backup.main(['restore', 'safe.zip', '--apply']) == 0
    sessions = SessionStore(site / 'new-sessions/sessions.sqlite3').load_state()['sessions']
    assert sessions['default']['cwd'] == str(site / 'new-project')
    assert sessions['custom']['cwd'] == str(custom)
    assert (site / 'new-project').is_dir()
    assert original.load_state()['sessions']['default']['cwd'] == str(old_workspace)


def test_backup_restores_queued_delivery_decision(site):
    root = site / 'tasks'
    run = {
        'name': 't', 'run_id': 't-run-1', 'delivery_attempts': 1,
        'status': 'success', 'delivery_status': 'unknown', 'started_at': 10,
    }
    (root / '.state.json').write_text(json.dumps({'tasks': {}, 'runs': {run['run_id']: run}}))
    accepted, _ = resolve_delivery(run['run_id'], 'sent', root, expected_attempt=run['delivery_attempts'])
    assert accepted
    decision = decision_path(root, run)
    assert backup.main(['create', 'safe.zip']) == 0
    decision.unlink()

    assert backup.main(['restore', 'safe.zip', '--apply']) == 0
    assert list_runs(root, include_unresolved=True)[0]['pending_decision']
    assert decision.read_bytes() == b'sent'
    decision.write_bytes(b'unsent')
    assert backup.main(['restore', 'safe.zip', '--apply']) != 0
    assert decision.read_bytes() == b'unsent'
    decision.write_bytes(b'incomplete')
    assert backup.main(['create', 'bad.zip']) != 0


def test_legacy_public_config_without_approval_mode_defaults_to_ask(site, monkeypatch):
    config_yaml = b'language: en\n'
    with zipfile.ZipFile('legacy.zip', 'w') as archive:
        archive.writestr('config.yaml', config_yaml)
        archive.writestr('manifest.json', json.dumps({
            'version': 1, 'secrets': False, 'sha256': {'config.yaml': hashlib.sha256(config_yaml).hexdigest()},
        }))
    target = site / 'receiver/config.yaml'
    monkeypatch.setenv('ZA_CONFIG_PATH', str(target))
    monkeypatch.delenv('ZA_PERMISSION_MODE', raising=False)
    assert backup.main(['restore', 'legacy.zip', '--apply']) == 0
    assert yaml.safe_load(target.read_text())['permissions'] == {'mode': 'ask'}


def _write_archive(path, members, *, version=2, secrets=False, **metadata):
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        archive.writestr('manifest.json', json.dumps({
            'version': version, 'secrets': secrets,
            'sha256': {name: hashlib.sha256(data).hexdigest() for name, data in members.items()},
            **metadata,
        }))


@pytest.mark.parametrize(('attempt', 'status'), [(1, 'pending'), (2, 'unknown'), (2, 'sent')])
def test_restore_refuses_to_requeue_consumed_delivery_decision(site, capsys, attempt, status):
    ledger = site / 'tasks/.state.json'
    run = {
        'name': 't', 'run_id': 't-run', 'delivery_attempts': 1,
        'status': 'success', 'delivery_status': 'unknown',
    }
    state = {'tasks': {}, 'runs': {run['run_id']: run}}
    ledger.write_text(json.dumps(state))
    assert resolve_delivery(run['run_id'], 'unsent', ledger.parent, expected_attempt=1)[0]
    queued = decision_path(ledger.parent, run)
    assert backup.main(['create', 'before.zip']) == 0
    queued.unlink()
    run.update(delivery_attempts=attempt, delivery_status=status)
    live = json.dumps(state)
    ledger.write_text(live)
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'before.zip', *flags]) != 0
        assert 'scheduler delivery' in capsys.readouterr().err.lower()
    assert ledger.read_text() == live
    assert not queued.exists()


def test_restore_requires_resolution_of_conflicting_legacy_ledger(site, capsys):
    live = site / 'tasks/.state.json'
    old = site / 'tasks/state.json'
    cancelled = b'{"tasks":{"once":{"last_status":"cancelled","run_id":"old"}}}'
    _write_archive(site / 'legacy.zip', {
        'scheduler/state.json': cancelled,
        'scheduler/once.json': b'{"enabled":true}',
    }, permission_mode='full')
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'legacy.zip', *flags]) != 0
        assert 'legacy scheduler ledger' in capsys.readouterr().err.lower()
    assert not old.exists()
    assert not (site / 'tasks/once.json').exists()
    live.unlink()
    assert backup.main(['restore', 'legacy.zip', '--apply']) == 0
    assert old.read_bytes() == cancelled


def test_restore_does_not_mistake_task_named_state_for_legacy_ledger(site):
    _write_archive(site / 'task.zip', {
        'scheduler/state.json': b'{"enabled":true,"prompt":"Check the forecasts"}',
    }, permission_mode='full')
    assert backup.main(['restore', 'task.zip', '--apply']) == 0
    assert json.loads((site / 'tasks/state.json').read_text())['enabled'] is True


def test_config_free_legacy_backup_requires_effective_ask(site, monkeypatch, capsys):
    target = site / 'receiver/config.yaml'
    monkeypatch.setenv('ZA_CONFIG_PATH', str(target))
    monkeypatch.setenv('ZA_MEMORY_DIR', str(target.parent / 'memory'))
    monkeypatch.delenv('ZA_PERMISSION_MODE', raising=False)
    _write_archive(site / 'legacy.zip', {'memory/user_profile.md': b'Profile'}, version=1)
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'legacy.zip', *flags]) != 0
        assert 'requires ask approval' in capsys.readouterr().err
    assert not target.parent.exists()
    monkeypatch.setenv('ZA_PERMISSION_MODE', 'ask')
    assert backup.main(['restore', 'legacy.zip', '--apply']) == 0
    assert (target.parent / 'memory/user_profile.md').read_bytes() == b'Profile'


@pytest.mark.parametrize(('with_session', 'legacy_metadata'), [(True, False), (False, False), (False, True)])
def test_restore_validates_and_rebases_session_and_checkpoint_plans(site, capsys, with_session, legacy_metadata):
    from zero_agent.core import checkpoint

    config = site / 'config.yaml'
    local = json.loads(config.read_text())
    source, receiver = (site / name for name in ('source-project', 'receiver-project'))
    local.update(workspace_dir=str(source))
    config.write_text(json.dumps(local))
    source_plan = source / 'plan_task/plan.md'
    source_plan.parent.mkdir(parents=True)
    source_plan.write_text('Source plan')
    if with_session:
        store = SessionStore(site / 'chats/sessions.sqlite3')
        store.initialize()
        store.persist_session({
            'id': 'planned', 'cwd': str(source), 'plan_path': str(source_plan), 'plan_status': 'ready',
        }, [])
    contract = {'task_id': 'planned', 'mode': 'plan', 'plan_path': str(source_plan)}
    saved = checkpoint.save(site / 'chats', 'planned', {
        'version': checkpoint.CHECKPOINT_VERSION, 'session_id': 'planned', 'status': 'running',
        'cwd': str(source), 'plan_path': str(source_plan),
        'handler': {'task_contract': contract}, 'pending': {'contract': contract},
    })
    if legacy_metadata:
        _write_archive(site / 'plan.zip', {'sessions/checkpoints/planned.json': saved.read_bytes()},
                       permission_mode='full')
    else:
        assert backup.main(['create', 'plan.zip']) == 0

    local.update(workspace_dir=str(receiver), sessions_dir='receiver-sessions')
    config.write_text(json.dumps(local))
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'plan.zip', *flags]) != 0
        assert 'unavailable' in capsys.readouterr().err.lower()
    assert not (site / 'receiver-sessions').exists()
    receiver_plan = receiver / 'plan_task/plan.md'
    receiver.mkdir()
    (receiver / 'plan_task').symlink_to(source_plan.parent, target_is_directory=True)
    assert backup.main(['restore', 'plan.zip']) != 0
    (receiver / 'plan_task').unlink()
    receiver_plan.parent.mkdir()
    receiver_plan.write_text('Receiver plan')
    assert backup.main(['restore', 'plan.zip']) == 0
    assert not (site / 'receiver-sessions').exists()
    assert backup.main(['restore', 'plan.zip', '--apply']) == 0
    restored = checkpoint.load(site / 'receiver-sessions/checkpoints/planned.json')
    assert restored['cwd'] == str(receiver)
    assert restored['plan_path'] == str(receiver_plan)
    assert restored['handler']['task_contract']['plan_path'] == str(receiver_plan)
    assert restored['pending']['contract']['plan_path'] == str(receiver_plan)
    if with_session:
        session = SessionStore(site / 'receiver-sessions/sessions.sqlite3').load_state()['sessions']['planned']
        assert session['cwd'] == str(receiver)
        assert session['plan_path'] == str(receiver_plan)


def test_private_backup_with_incomplete_backend_cannot_replace_config(site, capsys):
    config = site / 'config.yaml'
    live = config.read_text()
    incoming = json.loads(live)
    del incoming['llm_backends']['default']['provider']
    _write_archive(site / 'broken.zip', {'config.yaml': json.dumps(incoming).encode()}, secrets=True)
    for flags in ([], ['--apply']):
        assert backup.main(['restore', 'broken.zip', '--include-secrets', *flags]) != 0
        assert 'restored configuration' in capsys.readouterr().err.lower()
    assert config.read_text() == live


def test_interrupted_memory_edit_is_excluded_from_backup_and_restore(site, capsys):
    from zero_agent.memory.journal import SCHEMA

    note = site / 'notes/user_profile.md'
    displaced = note.parent / '.memory-edit-operation/old'
    displaced.parent.mkdir()
    note.rename(displaced)
    path = note.parent / 'preferences.db'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.execute('INSERT INTO memory_pending (target, operation, path, source, task_id) '
                   'VALUES (?, ?, ?, ?, ?)', (note.name, 'operation', note.name, 'private', ''))
    assert backup.main(['create', 'interrupted.zip']) != 0
    assert 'pending memory edit' in capsys.readouterr().err.lower()
    assert not (site / 'interrupted.zip').exists()

    _write_archive(site / 'before-fix.zip', {'memory/preferences.db': path.read_bytes()}, permission_mode='full')
    _write_archive(site / 'profile.zip', {'memory/user_profile.md': b'Replacement'}, permission_mode='full')
    for flags in ([], ['--apply']):
        for archive in ('before-fix.zip', 'profile.zip'):
            assert backup.main(['restore', archive, *flags]) != 0
            assert 'pending memory edit' in capsys.readouterr().err.lower()
    assert displaced.read_text() == 'Hello'
    assert not note.exists()


def test_backup_restores_durable_child_events_directory(site):
    root = site / 'tasks'
    run_dir = root / 'children' / hashlib.sha256(b't-run').hexdigest()
    run_dir.mkdir(parents=True)
    events = run_dir / 'events.jsonl'
    events.write_text('{"event":"started"}\n')
    (run_dir / 'ephemeral.jsonl').write_text('runtime scratch')
    assert backup.main(['create', 'children.zip']) == 0
    events.unlink()
    assert backup.main(['restore', 'children.zip', '--apply']) == 0
    assert events.read_text() == '{"event":"started"}\n'
    with zipfile.ZipFile('children.zip') as archive:
        assert f'scheduler/{run_dir.relative_to(root).as_posix()}/ephemeral.jsonl' not in archive.namelist()

def test_create_with_relative_snapshot_tempdir(site, monkeypatch):
    from contextlib import contextmanager

    tempdir = backup.tempfile.TemporaryDirectory

    @contextmanager
    def relative_tempdir(*args, **kwargs):
        with tempdir(*args, **kwargs) as directory:
            yield os.path.relpath(directory)

    monkeypatch.setattr(backup.tempfile, 'TemporaryDirectory', relative_tempdir)
    with closing(sqlite3.connect(site / 'notes/preferences.db')) as db:
        db.execute('CREATE TABLE preferences(value TEXT)')
    assert backup.main(['create', 'relative.zip']) == 0
    assert (site / 'relative.zip').is_file()
