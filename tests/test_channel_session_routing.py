"""Channel behavior exercised at the message and control boundary."""
import json
from pathlib import Path
from threading import Event

import pytest

from zero_agent.extensions.builtin.channels.shared.session_router import SessionRouter
from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.core.agent import ZeroAgent
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.llm.base import MockFunction, MockResponse, MockToolCall
from zero_agent.llm.sessions import LiteLLMSession


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv('TG_ALLOWED_USERS', '1,2')
    monkeypatch.setenv('QQ_ALLOWED_USERS', 'a,b,mod,member,other')
    monkeypatch.setenv('ZA_ALLOW_GROUP_CHATS', '1')
    monkeypatch.delenv('ZA_QQ_ACCOUNT_ID', raising=False)
    monkeypatch.delenv('ZA_QQ_ADMINS', raising=False)
    return AgentConfig(
        llm_backends={
            name: LLMBackendConfig(name, 'openai', 'unused', 'http://127.0.0.1:1', name)
            for name in ('one', 'two')
        },
        default_backend='one',
        max_turns=4,
    )


def terminal(stream):
    while True:
        event = stream.get(timeout=5)
        if event['type'] == 'terminal':
            return event


def test_stop_does_not_interrupt_another_conversation(tmp_path, monkeypatch, config):
    started = {key: Event() for key in ('A', 'B')}
    release = Event()

    def run(self, text, **kwargs):
        started[text].set()
        assert release.wait(5)
        yield 'result'
        return TerminalEvent(status=TerminalStatus.COMPLETED, text=text)

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('telegram', 'bot', root=tmp_path, config=config) as router:
        a = router.bind('1', '1')
        b = router.bind('2', '2')
        first, second = a.put_task('A'), b.put_task('B')
        try:
            assert started['A'].wait(5) and started['B'].wait(5)
            router.bind('1', '1').command('/stop')
        finally:
            release.set()
        assert terminal(first)['status'] == 'cancelled'
        assert terminal(second)['status'] == 'completed'


def test_keys_models_and_archives_survive_restart_without_crossing_accounts(tmp_path, config):
    with SessionRouter('qq', 'main', root=tmp_path, config=config, admins={'mod'}) as router:
        old = router.bind('abc:1', 'mod', group=True, topic='2')
        member = router.bind('abc:1', 'member', group=True, topic='2')
        assert member.session_id == old.session_id
        member.command('/llm 1')
        assert old.llm_no == 0
        old.command('/llm 1')
        assert member.llm_no == 1
        assert router.bind('abc', 'mod', group=True, topic='1:2').llm_no == 0
        assert router.bind('abc:1', 'mod', topic='2').llm_no == 0
        member.command('/new')
        assert router.bind('abc:1', 'mod', group=True, topic='2').session_id == old.session_id
    with SessionRouter('qq', 'main', root=tmp_path, config=config, admins={'mod'}) as router:
        current = router.bind('abc:1', 'mod', group=True, topic='2')
        assert current.llm_no == 1
        current.command('/new')
        fresh = router.bind('abc:1', 'mod', group=True, topic='2')
        assert fresh.session_id != current.session_id
        assert terminal(current.put_task('late'))['reason'] == 'stale_session'
        assert current.session_id in fresh.command('/continue')
        assert current.session_id not in router.bind('other', 'other').command('/continue')
        fresh.command('/restore')
        assert router.bind('abc:1', 'mod', group=True, topic='2').llm_no == 1
    with SessionRouter('qq', 'another', root=tmp_path, config=config) as router:
        assert router.bind('abc:1', 'mod', group=True, topic='2').llm_no == 0


def test_fifo_bounds_dedup_and_late_timeout(tmp_path, config, monkeypatch):
    entered, release = Event(), Event()
    seen = []

    def run(self, text, **kwargs):
        seen.append(text)
        entered.set()
        assert release.wait(5)
        yield text
        return TerminalEvent(status=TerminalStatus.COMPLETED, text=text)

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('qq', 'main', config=config, root=tmp_path, max_pending=1) as router:
        first = router.bind('room', 'a', group=True, message_id='1')
        stream = first.put_task('first')
        try:
            assert entered.wait(5)
            second = router.bind('room', 'b', group=True, message_id='2')
            queued = second.put_task('second')
            assert terminal(router.bind('room', 'b', group=True).put_task('excess'))['reason'] == 'busy'
            router.bind('room', 'b', group=True).command('/stop')
        finally:
            release.set()
        assert terminal(stream)['status'] == 'completed'
        first.abort()
        assert terminal(queued)['status'] == 'completed'
        assert seen == ['first', 'second']
    with SessionRouter('qq', 'main', config=config, root=tmp_path) as router:
        duplicate = router.bind('room', 'a', group=True, message_id='1')
        assert terminal(duplicate.put_task('first'))['reason'] == 'duplicate'


def test_waiting_routes_one_reply_across_restart(tmp_path, config, monkeypatch):
    responses = iter([
        ('ask_user', {'question': 'Which file?', 'candidates': ['a', 'b']}),
        ('complete_task', {'answer': 'finished'}),
    ])

    def chat(self, *args, **kwargs):
        name, payload = next(responses)
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name=name, arguments=json.dumps(payload)), id=name,
        )])

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        session = router.bind('group', 'a', group=True)
        wait = terminal(session.put_task('ask'))
        assert wait['status'] == 'waiting', wait
        reply = f"/reply {wait['wait_id']} a"
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        owner = router.bind('group', 'a', group=True)
        assert wait['wait_id'] in owner.command('/status')
        assert terminal(router.bind('group', 'b', group=True).put_task(reply))['status'] == 'failed'
        assert terminal(owner.put_task('unrelated'))['status'] == 'failed'
        done = terminal(router.bind('group', 'a', group=True).put_task(reply))
        assert done['status'] == 'completed', done
        assert done['certificate']['task_id'] == wait['task_id']
        assert terminal(router.bind('group', 'a', group=True).put_task(reply))['status'] == 'failed'


def test_media_and_inputs_have_distinct_owners(tmp_path, config):
    with SessionRouter('qq', 'main', config=config, root=tmp_path) as router:
        a = router.bind('a', 'a')
        b = router.bind('b', 'b')
        file = Path(a.media_dir) / 'data.png'
        file.write_bytes(b'private')
        assert not (Path(b.media_dir) / file.name).exists()
        assert terminal(b.put_task('read', images=[str(file)]))['reason'] == 'invalid_attachment'


def test_revocation_and_stale_menu_do_not_change_backend(tmp_path, config, monkeypatch):
    with SessionRouter('qq', 'main', root=tmp_path, config=config) as router:
        menu = router.bind('a', 'a', message_id='callback:10')
        monkeypatch.setenv('QQ_ALLOWED_USERS', 'b')
        menu.command('/llm 1')
        assert menu.llm_no == 0
        assert terminal(menu.put_task('x'))['reason'] == 'access_revoked'
        monkeypatch.setenv('QQ_ALLOWED_USERS', 'a')
        router.bind('a', 'a').command('/new')
        menu.command('/llm 1')
        assert router.bind('a', 'a').llm_no == 0


def test_private_history_survives_cold_restore(tmp_path, config, monkeypatch):
    histories = []

    def chat(self, *args, **kwargs):
        histories.append(json.dumps(self.history))
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name='complete_task', arguments='{"answer":"ok"}'), id='end',
        )])

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('qq', 'main', root=tmp_path, config=config) as router:
        assert terminal(router.bind('a', 'a').put_task('alpha-scope'))['status'] == 'completed'
        assert terminal(router.bind('b', 'b').put_task('beta-scope'))['status'] == 'completed'
        assert 'alpha-scope' not in histories[-1]
    with SessionRouter('qq', 'main', root=tmp_path, config=config) as router:
        assert terminal(router.bind('a', 'a').put_task('again'))['status'] == 'completed'
        assert 'alpha-scope' in histories[-1]
        assert 'beta-scope' not in histories[-1]


def test_reply_preparation_failure_keeps_the_wait_and_completed_history(tmp_path, config, monkeypatch):
    from zero_agent.runners import session_runtime

    responses = iter([
        ('complete_task', {'answer': 'First result'}),
        ('ask_user', {'question': 'Which file?'}),
        ('complete_task', {'answer': 'Second result'}),
        ('complete_task', {'answer': 'Third result'}),
    ])
    histories = []

    def chat(self, *args, **kwargs):
        histories.append(json.dumps(self.history))
        name, payload = next(responses)
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name=name, arguments=json.dumps(payload)), id=name,
        )])

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        bind = lambda: router.bind('a', 'a')
        assert terminal(bind().put_task('First objective'))['status'] == 'completed'
        wait = terminal(bind().put_task('Second objective'))
        assert wait['status'] == 'waiting'
        reply = f"/reply {wait['wait_id']} report"

        def unavailable(*args, **kwargs):
            raise RuntimeError('Model temporarily unavailable')

        with monkeypatch.context() as patch:
            patch.setattr(session_runtime, 'make_runner', unavailable)
            assert terminal(bind().put_task(reply))['status'] == 'failed'
        assert wait['wait_id'] in bind().command('/status')
        assert terminal(bind().put_task(reply))['status'] == 'completed'
        assert terminal(bind().put_task('Third objective'))['status'] == 'completed'
        assert all(text in histories[-1] for text in (
            'First objective', 'First result', 'Second objective', 'Second result',
        ))
        assert '"content": "report"' not in histories[-1]


def test_disappearing_reply_image_leaves_original_wait_retryable(tmp_path, config, monkeypatch):
    from zero_agent.runners import session_runtime

    responses = iter([
        ('ask_user', {'question': 'Which file?'}),
        ('complete_task', {'answer': 'Finished'}),
    ])

    def chat(self, *args, **kwargs):
        name, payload = next(responses)
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name=name, arguments=json.dumps(payload)), id=name,
        )])

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        bind = lambda: router.bind('a', 'a')
        wait = terminal(bind().put_task('Find the answer'))
        assert wait['status'] == 'waiting'
        session = bind()
        image = Path(session.media_dir) / 'photo.png'
        image.write_bytes(b'photo')
        make_runner = session_runtime.make_runner

        def no_longer_available(*args, **kwargs):
            image.unlink()
            return make_runner(*args, **kwargs)

        reply = f"/reply {wait['wait_id']} this one"
        with monkeypatch.context() as patch:
            patch.setattr(session_runtime, 'make_runner', no_longer_available)
            assert terminal(session.put_task(reply, images=[str(image)]))['status'] == 'failed'
        assert wait['wait_id'] in bind().command('/status')
        completed = terminal(bind().put_task(reply))
        assert completed['status'] == 'completed'
        assert completed['certificate']['task_id'] == wait['task_id']


def test_outputs_are_frozen_before_the_next_request_and_released_after_delivery(
    tmp_path, config, monkeypatch,
):
    def run(self, text, **kwargs):
        (Path(self.config.workspace_dir) / 'report.txt').write_text(text, encoding='utf-8')
        yield 'progress'
        return TerminalEvent(status=TerminalStatus.COMPLETED, text='[FILE:report.txt]')

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        first = router.bind('a', 'a').put_task('first report')
        second = router.bind('a', 'a').put_task('second report')
        first_result = first.get(timeout=5)
        second_result = second.get(timeout=5)
        assert first_result['type'] == second_result['type'] == 'terminal'
        with first_result['files'] as first_files, second_result['files'] as second_files:
            first_path, second_path = Path(first_files[0]), Path(second_files[0])
            assert first_path.name == second_path.name == 'report.txt'
            assert first_path.read_text(encoding='utf-8') == 'first report'
            assert second_path.read_text(encoding='utf-8') == 'second report'
        assert not first_path.exists() and not second_path.exists()


@pytest.mark.parametrize(('interrupt', 'reason'), [
    ('revoke', 'access_revoked'),
    ('stop', 'user_cancelled'),
])
def test_attachment_copy_does_not_outlive_delivery_permission(
    tmp_path, config, monkeypatch, interrupt, reason,
):
    from zero_agent.extensions.builtin.channels.common import OutputFiles

    copied, release = Event(), Event()
    paths = []
    capture = OutputFiles.capture

    def blocked_capture(self, name, stream):
        capture(self, name, stream)
        paths.extend(self.paths)
        copied.set()
        assert release.wait(5)

    def run(self, text, **kwargs):
        (Path(self.config.workspace_dir) / 'report.txt').write_text(text)
        yield 'progress'
        return TerminalEvent(status=TerminalStatus.COMPLETED, text='Finished [FILE:report.txt]')

    monkeypatch.setattr(OutputFiles, 'capture', blocked_capture)
    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        stream = router.bind('a', 'a').put_task('Report')
        try:
            assert copied.wait(5)
            if interrupt == 'revoke':
                monkeypatch.setenv('QQ_ALLOWED_USERS', 'b')
            else:
                assert '正在停止' in router.bind('a', 'a').command('/stop')
        finally:
            release.set()
        result = terminal(stream)
        assert result['reason'] == reason
        assert 'files' not in result
        assert 'Finished' not in result['text']
        assert not Path(paths[0]).exists()


def test_telegram_captures_only_visible_attachment_markers(tmp_path, config, monkeypatch):
    def run(self, text, **kwargs):
        for name in ('visible.txt', 'file-contents.txt', 'thinking.txt'):
            (Path(self.config.workspace_dir) / name).write_text(name)
        yield 'progress'
        return TerminalEvent(
            status=TerminalStatus.COMPLETED,
            text=('Ready [FILE:visible.txt] <file_content>[FILE:file-contents.txt]</file_content>'
                  '<thinking>[FILE:thinking.txt]</thinking>'),
        )

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('telegram', 'bot', root=tmp_path, config=config) as router:
        result = terminal(router.bind('1', '1').put_task('Report'))
        with result['files'] as paths:
            assert [Path(path).name for path in paths] == ['visible.txt']


def test_attachment_copy_failure_retains_certified_exchange(tmp_path, config, monkeypatch):
    from zero_agent.extensions.builtin.channels.common import OutputFiles

    histories = []

    def chat(self, *args, **kwargs):
        histories.append(json.dumps(self.history))
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name='complete_task', arguments='{"answer":"Report prepared [FILE:report.txt]"}'),
            id='done',
        )])

    def no_space(*args):
        raise OSError('Temporary storage full')

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    monkeypatch.setattr(OutputFiles, 'capture', no_space)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        session = router.bind('a', 'a')
        workspace = Path(session.workspace_dir)
        workspace.mkdir(parents=True)
        (workspace / 'report.txt').write_text('report contents')
        result = terminal(session.put_task('Prepare first report'))
        assert result['status'] == 'completed'
        assert result['attachment_error']
        assert not result.get('files')
        assert terminal(router.bind('a', 'a').put_task('Next request'))['status'] == 'completed'
        assert 'Prepare first report' in histories[-1]
        assert 'Report prepared' in histories[-1]


def test_wechat_request_exposes_activity_before_completion(tmp_path, config, monkeypatch):
    release = Event()

    def run(self, text, **kwargs):
        yield 'internal progress text'
        assert release.wait(5)
        return TerminalEvent(status=TerminalStatus.COMPLETED, text='done')

    monkeypatch.setenv('WECHAT_ALLOWED_USERS', 'alice')
    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('wechat', 'bot', root=tmp_path, config=config) as router:
        stream = router.bind('alice', 'alice').put_task('Report')
        try:
            assert stream.get(timeout=2) == {'type': 'activity'}
        finally:
            release.set()
        assert terminal(stream)['status'] == 'completed'


def test_commit_failure_notifies_queued_requests(tmp_path, config, monkeypatch):
    from zero_agent.runners.channel_store import ChannelStore

    entered, release = Event(), Event()

    def run(self, text, **kwargs):
        entered.set()
        assert release.wait(5)
        yield text
        return TerminalEvent(status=TerminalStatus.COMPLETED, text=text)

    def fail(*args, **kwargs):
        raise OSError('Storage unavailable')

    monkeypatch.setattr(ZeroAgent, 'run', run)
    monkeypatch.setattr(ChannelStore, 'finish', fail)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        first = router.bind('a', 'a').put_task('first')
        try:
            assert entered.wait(5)
            second = router.bind('a', 'a').put_task('second')
        finally:
            release.set()
        assert terminal(first)['reason'] == 'channel_storage_error'
        assert terminal(second)['reason'] == 'channel_storage_error'


def test_restoring_an_archive_keeps_completed_text_without_old_attachments(
    tmp_path, config, monkeypatch,
):
    from zero_agent.utils.image_input import IMAGE_REF_TYPE

    responses = iter([
        ('complete_task', {'answer': 'Initial result'}),
        ('ask_user', {'question': 'Which report?'}),
        ('complete_task', {'answer': 'Restored result'}),
    ])
    histories = []
    model_inputs = []

    def chat(self, messages, **kwargs):
        histories.append(json.dumps(self.history))
        model_inputs.append(messages)
        name, payload = next(responses)
        yield ''
        return MockResponse(tool_calls=[MockToolCall(
            function=MockFunction(name=name, arguments=json.dumps(payload)), id=name,
        )])

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        def bind():
            return router.bind('a', 'a')

        session = bind()
        image = Path(session.media_dir) / 'original.png'
        image.write_bytes(b'image')
        assert terminal(session.put_task(
            f'Original request [image:{image}]', images=[str(image)],
        ))['status'] == 'completed'
        assert any(block == {'type': IMAGE_REF_TYPE, 'path': str(image)}
                   for message in model_inputs[0] if isinstance(message.get('content'), list)
                   for block in message['content'])
        assert terminal(bind().put_task(
            f'Unfinished request [image:{image}]', images=[str(image)],
        ))['status'] == 'waiting'
        assert '已取消等待' in bind().command('/cancel')
        bind().command('/new')
        bind().command('/restore')
        restored = bind()
        assert restored.session_id != session.session_id
        assert terminal(restored.put_task('Continue'))['status'] == 'completed'
        assert 'Original request' in histories[-1]
        assert 'Initial result' in histories[-1]
        assert 'Unfinished request' not in histories[-1]
        assert str(image) not in histories[-1]


def test_archive_restore_trims_legacy_text_tool_turn_and_preserves_path_surroundings(tmp_path, config):
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        bind = lambda: router.bind('a', 'a')
        original = bind()
        runtime = router._runtime
        workspace = Path(original.workspace_dir)
        history = [
            {'role': 'user', 'content': 'Prepare files'},
            {'role': 'assistant', 'content': (
                f'Use {workspace / "run.md"}, then check the summary in '
                f'`{workspace / "notes for today.txt"}`. [FILE:{workspace / "notes for today.txt"}]'
            )},
            {'role': 'user', 'content': '=== USER ===\nUnfinished question\n=== ASSISTANT ===\n'},
            {'role': 'assistant', 'content': (
                '<tool_use>{"name":"ask_user","arguments":{"question":"Which one?"}}</tool_use>'
            )},
        ]
        with runtime.lock:
            assert runtime.store.accept(original.session_id, original.request_id, None)
            runtime.store.finish(original.session_id, original.request_id, 'waiting', history=json.dumps(history))
        bind().command('/new')
        bind().command('/restore')
        restored = bind()
        with runtime.lock:
            assert runtime.store.history(restored.session_id) == [
                history[0],
                {'role': 'assistant', 'content': (
                    'Use [archived attachment], then check the summary in '
                    '`[archived attachment]`. [archived attachment]'
                )},
            ]


def test_readiness_checks_default_and_constructed_backends(tmp_path, config):
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        assert router.llmclient is config.llm_backends['one']
        config.llm_backends['two'].model = ''
        assert router.llmclient is None
        config.llm_backends['two'].model = 'two'
        config.default_backend = 'missing'
        assert router.llmclient is None
        config.default_backend = ''
        assert router.llmclient is config.llm_backends['one']


def test_channel_review_requests_missing_material_without_host_operations(tmp_path, config, monkeypatch):
    prompts = []

    def run(self, text, **kwargs):
        prompts.append(text)
        yield ''
        return TerminalEvent(status=TerminalStatus.COMPLETED, text='reviewed')

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        help_item = terminal(router.bind('a', 'a').put_task('/review --help'))
        assert help_item['status'] == 'completed'
        assert prompts == []
        assert terminal(router.bind('a', 'a').put_task('/review notes.txt'))['status'] == 'completed'
        assert all(word in prompts[0] for word in ('file_read', 'ask_user', 'notes.txt'))
        assert all(word not in prompts[0] for word in ('git diff', 'code_run', 'memory/sops'))


def test_timeout_for_a_queued_request_leaves_the_active_request_running(tmp_path, config, monkeypatch):
    entered, release = Event(), Event()

    def run(self, text, **kwargs):
        entered.set()
        assert release.wait(5)
        yield text
        return TerminalEvent(status=TerminalStatus.COMPLETED, text=text)

    monkeypatch.setattr(ZeroAgent, 'run', run)
    with SessionRouter('qq', 'bot', root=tmp_path, config=config) as router:
        first = router.bind('a', 'a').put_task('first')
        try:
            assert entered.wait(5)
            queued = router.bind('a', 'a')
            second = queued.put_task('second')
            queued.abort()
            assert terminal(second)['reason'] == 'withdrawn'
        finally:
            release.set()
        assert terminal(first)['status'] == 'completed'
