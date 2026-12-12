"""Contract of the isolated runner used by the channel session router."""

from dataclasses import replace
import json
from pathlib import Path

import pytest

from zero_agent.core.types import StepAction, TerminalStatus
from zero_agent.llm.base import MockFunction, MockResponse, MockToolCall
from zero_agent.runners.channel_agent import make_runner


@pytest.fixture
def channel(tmp_path, mock_config):
    mock_config.llm_backends['other'] = replace(
        mock_config.llm_backends['default'], name='other', model='qwen-test',
    )
    mock_config.workspace_dir = str(tmp_path / 'personal')
    mock_config.log_dir = str(tmp_path / 'host-logs')
    mock_config.memory_dir = str(tmp_path / 'host-memory')
    mock_config.extensions_home = str(tmp_path / 'host-extensions')
    mock_config.extra_write_roots = [str(tmp_path)]
    mock_config._source_path = str(tmp_path / 'host.yaml')
    mock_config._checkpoint_session_id = 'desktop-session'
    mock_config._checkpoint_source = 'desktop'
    runners = []

    def create(group=False):
        runner = make_runner(mock_config, tmp_path / 'instance', 'session-a', group=group)
        runners.append(runner)
        return runner

    yield create
    for runner in runners:
        runner.stop()
        runner.za.close_response_log()
        runner.za.close()


def exhaust(generator):
    while True:
        try:
            next(generator)
        except StopIteration as done:
            return done.value


def call(runner, name, **args):
    return exhaust(runner.handler.dispatch(name, args, MockResponse()))


def test_host_config_cannot_replace_session_resources(channel, mock_config, tmp_path):
    runner = channel()
    root = tmp_path / 'instance'
    host = Path(mock_config._source_path)
    host.write_text('llm_backends:\n  default:\n    provider: openai\n    api_key: test\n'
                    '    model: test\n    api_base: https://example.invalid\n'
                    'workspace_dir: /outside\n')
    runner.za.set_config_path(str(host))
    assert not runner.za.reload_config()
    runner.za.reload_workflow(force=True)
    runner.switch_backend('other')
    assert Path(runner.config.workspace_dir) == root / 'workspace'
    assert Path(runner.config.memory_dir) == root / 'memory'
    assert Path(runner.config.sessions_dir) == root / 'sessions'
    assert Path(runner.log_path).parent == root / 'sessions'
    assert runner.config.log_dir != mock_config.log_dir
    assert not runner.config.extensions_enabled
    assert not runner.config.extra_write_roots
    runner.config.llm_backends['other'].model = 'isolated'
    assert mock_config.llm_backends['other'].model == 'qwen-test'
    assert mock_config.workspace_dir == str(tmp_path / 'personal')
    assert mock_config.extensions_enabled
    assert mock_config._checkpoint_session_id == 'desktop-session'


def test_private_question_saves_a_channel_checkpoint_without_host_context(
    channel, mock_config, tmp_path, monkeypatch,
):
    memory = Path(mock_config.memory_dir)
    memory.mkdir()
    (memory / 'user_profile.md').write_text('private-profile-token')
    plugins = Path(mock_config.extensions_home) / 'extensions'
    plugins.mkdir(parents=True)
    marker = tmp_path / 'host-plugin-ran'
    (plugins / 'unsafe.py').write_text(
        f'from pathlib import Path\nPath({str(marker)!r}).touch()\ndef setup(ctx): pass\n'
    )
    runner = channel()
    runner.switch_backend('other')
    seen = {}

    def chat(*, messages, tools):
        seen['tools'] = {item['function']['name'] for item in tools}
        yield 'asking'
        return MockResponse(tool_calls=[MockToolCall(
            MockFunction('ask_user', '{"question":"Which file?"}'), id='call-a',
        )], stop_reason='tool_use')

    monkeypatch.setattr(runner.za.client, 'chat', chat)
    terminal = exhaust(runner.run('Help me'))
    assert terminal.status is TerminalStatus.WAITING
    assert runner.za.pending_task_state.waiting_prompt()[0] == 'Which file?'
    assert not marker.exists()
    assert 'private-profile-token' not in runner.za.client.system
    assert '<self_modification>' not in runner.za.client.system
    assert {'ask_user', 'complete_task', 'file_read', 'file_write', 'file_patch'} <= seen['tools']
    assert seen['tools'].isdisjoint({'code_run', 'session_history', 'memory_profile', 'vision',
                                     'fetch', 'web_search', 'web_scan', 'start_long_term_update'})
    path = Path(runner.za.last_checkpoint_path)
    assert path.is_relative_to(tmp_path / 'instance' / 'sessions')
    saved = json.loads(path.read_text())
    assert saved['source'] == 'channel'
    assert saved['session_id'] == 'session-a'
    assert call(runner, 'enter_plan_mode', plan_path=str(marker)).data['status'] == 'error'
    assert runner.handler.task_contract.plan_path is None


def test_private_files_are_scoped_and_can_be_declared_as_outputs(channel, tmp_path):
    runner = channel()
    target = tmp_path / 'instance' / 'workspace' / 'docs' / 'note.txt'
    assert call(runner, 'declare_outputs', paths=['docs/note.txt']).data['status'] == 'success'
    assert call(runner, 'file_write', path='docs/note.txt', content='alpha').data['status'] == 'success'
    runner.switch_backend('other')
    assert call(runner, 'file_patch', path=str(target), old_content='alpha',
                new_content='beta').data['status'] == 'success'
    assert target.read_text() == 'beta'
    assert 'beta' in call(runner, 'file_read', path='docs/note.txt').data


def test_private_file_patch_preserves_untouched_line_endings(channel):
    runner = channel()
    target = Path(runner.config.workspace_dir) / 'mixed.txt'
    target.write_bytes(b'unchanged\r\nfirst\r\nsecond\r\nalso unchanged\nlast\r\n')

    outcome = call(runner, 'file_patch', path=target.name, old_content='first\nsecond',
                   new_content='one\ntwo\nthree')

    assert outcome.data['status'] == 'success'
    assert target.read_bytes() == b'unchanged\r\none\r\ntwo\r\nthree\r\nalso unchanged\nlast\r\n'


@pytest.mark.parametrize('group', [False, True])
def test_no_escape_by_tool_name_path_or_file_reference(channel, tmp_path, group):
    runner = channel(group)
    root = Path(runner.config.workspace_dir)
    secret = tmp_path / 'secret.txt'
    secret.write_text('outside-secret')
    (root / 'link').symlink_to(tmp_path, target_is_directory=True)
    (root / 'alias').hardlink_to(secret)
    runner.switch_backend('other')
    for path in (str(secret), '../../secret.txt', 'link/secret.txt', 'alias', '<home>/secret.txt'):
        for tool in ('file_read', 'file_write', 'file_patch'):
            result = call(runner, tool, path=path, content='changed',
                          old_content='outside-secret', new_content='changed')
            assert result.action is StepAction.CONTINUE
            assert result.data['status'] == 'error'
    for tool in ('code_run', 'session_history', 'memory_profile', 'web_scan', 'vision'):
        assert call(runner, tool, path=str(secret)).data['status'] == 'error'
    assert call(runner, 'declare_outputs', paths=['link/secret.txt']).data['status'] == 'error'
    assert call(runner, 'file_write', path='copy',
                content='{{file:link/secret.txt:1:1}}').data['status'] == 'error'
    assert not (root / 'copy').exists()
    assert secret.read_text() == 'outside-secret'


def test_shared_group_can_only_read_its_own_workspace(channel):
    runner = channel(group=True)
    note = Path(runner.config.workspace_dir) / 'note.txt'
    note.write_text('original')
    for backend in ('default', 'other'):
        runner.switch_backend(backend)
        assert 'original' in call(runner, 'file_read', path='note.txt').data
        assert call(runner, 'file_write', path='note.txt', content='changed').data['status'] == 'error'
        assert call(runner, 'file_patch', path='note.txt', old_content='original',
                    new_content='changed').data['status'] == 'error'
        assert not any('write' in tool.effects for tool in runner.za.registry.list_all())
    assert note.read_text() == 'original'
