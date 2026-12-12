"""WeChat message handling at the iLink / session boundary."""

import queue
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from zero_agent.extensions.builtin.channels.common import snapshot_output_files
from zero_agent.extensions.builtin.channels.providers import wechat_app as wx


def message(actor, text, token, **fields):
    return {
        'message_type': wx.MSG_USER,
        'from_user_id': actor,
        'context_token': token,
        'item_list': [{'type': wx.ITEM_TEXT, 'text_item': {'text': text}}],
        **fields,
    }


@pytest.fixture
def inbox(monkeypatch):
    monkeypatch.setattr(wx, 'channel_is_linked', lambda source: source == 'wechat')
    monkeypatch.setattr(wx, 'ALLOWED', {'alice', 'bob'})
    monkeypatch.delenv('ZA_ALLOW_GROUP_CHATS', raising=False)
    bot = Mock(spec=wx.WxBotClient)
    bot.extract_text = wx.WxBotClient.extract_text
    bot.get_typing_ticket.return_value = ''
    router = Mock()
    workers = []

    def thread(**kwargs):
        worker = threading.Thread(**kwargs)
        workers.append(worker)
        return worker

    def finish():
        for worker in workers:
            worker.join(timeout=5)
            assert not worker.is_alive()

    monkeypatch.setattr(wx, 'threading', SimpleNamespace(Thread=thread, Event=threading.Event))
    return bot, router, finish


def test_stop_one_chat_while_other_chat_delivers_its_own_text_and_file(inbox, tmp_path):
    bot, router, finish = inbox
    alice, bob = Mock(), Mock()
    first, second = queue.Queue(), queue.Queue()
    alice.put_task.return_value = first
    bob.put_task.return_value = second
    alice.command.return_value = 'stopping'
    sessions = {'alice': alice, 'bob': bob}
    router.bind.side_effect = lambda chat, actor, **kw: sessions[chat]
    for name, session in sessions.items():
        folder = tmp_path / name
        folder.mkdir()
        session.workspace_dir = str(folder)
        (folder / 'answer.pdf').write_text(name)
    (tmp_path / 'bob' / 'outside.pdf').symlink_to(tmp_path / 'alice' / 'answer.pdf')

    wx.on_message(bot, message('alice', 'first', 'ctx-a'), router=router)
    wx.on_message(bot, message('bob', 'second', 'ctx-b'), router=router)
    wx.on_message(bot, message('alice', '/stop', 'ctx-stop'), router=router)
    second.put({'type': 'chunk', 'text': 'partial'})
    raw = 'Report [FILE:answer.pdf] [FILE:outside.pdf]'
    sent_files = []
    bot.send_file.side_effect = lambda user, path, *, context_token: sent_files.append(
        (user, Path(path).name, Path(path).read_bytes(), context_token),
    )
    second.put({'type': 'terminal', 'status': 'completed', 'text': raw,
                'files': snapshot_output_files(raw, bob.workspace_dir)})
    first.put({'type': 'terminal', 'status': 'cancelled', 'text': 'Hidden [FILE:answer.pdf]'})
    finish()

    alice.command.assert_called_once_with('/stop')
    bob.command.assert_not_called()
    bot.get_typing_ticket.assert_has_calls([call('alice', 'ctx-a'), call('bob', 'ctx-b')], any_order=True)
    bot.send_text.assert_has_calls([
        call('alice', 'stopping', context_token='ctx-stop'),
        call('bob', 'Report', context_token='ctx-b'),
        call('alice', wx.terminal_notice({'status': 'cancelled'}), context_token='ctx-a'),
    ], any_order=True)
    assert bot.send_text.call_count == 3
    assert sent_files == [('bob', 'answer.pdf', b'bob', 'ctx-b')]
    assert not Path(bot.send_file.call_args.args[1]).exists()


def test_group_commands_require_opt_in_a_room_and_an_authorized_member(inbox, monkeypatch):
    bot, router, _ = inbox
    group = message('alice', '/llm 1', 'ctx-room', group_id='room', message_id=18)
    wx.on_message(bot, group, router=router)
    monkeypatch.setenv('ZA_ALLOW_GROUP_CHATS', '1')
    wx.on_message(bot, dict(group, from_user_id='stranger'), router=router)
    wx.on_message(bot, message('alice', '/stop', 'ctx', is_group=True), router=router)
    monkeypatch.setattr(wx, 'ALLOWED', {'*'})
    wx.on_message(bot, message('room@chatroom', '/stop', 'ctx'), router=router)
    wx.on_message(bot, message('', '/stop', 'ctx'), router=router)
    router.bind.assert_not_called()
    bot.send_text.assert_not_called()

    router.bind.return_value.command.return_value = 'model 1'
    wx.on_message(bot, group, router=router)
    router.bind.assert_called_once_with('room', 'alice', group=True, message_id='18')
    router.bind.return_value.command.assert_called_once_with('/llm 1')
    bot.send_text.assert_called_once_with('room', 'model 1', context_token='ctx-room')


def test_incoming_files_are_new_scoped_files_and_are_not_echoed(inbox, tmp_path, monkeypatch):
    bot, router, finish = inbox
    session = router.bind.return_value
    media = tmp_path / 'incoming' / 'event-1'
    media.mkdir(parents=True)
    session.media_dir = str(media)
    session.workspace_dir = str(tmp_path)
    payloads = iter((b'first\x01', b'second\x01'))
    monkeypatch.setattr(wx, 'AES', SimpleNamespace(MODE_ECB=1, new=lambda *args: SimpleNamespace(decrypt=bytes)))
    monkeypatch.setattr(wx.requests, 'get', lambda *a, **kw: SimpleNamespace(content=next(payloads)))
    stream = queue.Queue()
    session.put_task.return_value = stream
    original = tmp_path / 'data.pdf'
    original.write_bytes(b'original')
    msg = message('alice', 'use these', 'ctx-upload')
    for kind, name in (('file_item', str(original)), ('image_item', r'..\..\data.pdf')):
        msg['item_list'].append({kind: {
            'file_name': name, 'media': {'encrypt_query_param': 'test'}, 'aeskey': 'ab' * 16,
        }})
    wx.on_message(bot, msg, router=router)
    text = session.put_task.call_args.args[0]
    paths = [Path(path) for path in re.findall(r'\[用户发送文件: (.*?)\]', text)]
    markers = ' '.join(f'[FILE:{path.relative_to(tmp_path)}]' for path in paths)
    raw = 'OK ' + markers
    excluded = session.put_task.call_args.kwargs['exclude_outputs']
    files = snapshot_output_files(raw, tmp_path, exclude=excluded)
    stream.put({'type': 'terminal', 'status': 'completed', 'text': raw, 'files': files or ()})
    finish()

    assert original.read_bytes() == b'original'
    assert [p.parent for p in paths] == [media, media]
    assert [p.read_bytes() for p in paths] == [b'first', b'second']
    assert session.put_task.call_args.kwargs['images'] == [str(paths[1])]
    bot.send_file.assert_not_called()
    bot.send_text.assert_called_once_with('alice', 'OK', context_token='ctx-upload')


@pytest.mark.parametrize('text', ['/reply w-1 yes', '/review changes'])
def test_task_commands_keep_request_scope_on_timeout(inbox, text):
    bot, router, finish = inbox
    session = router.bind.return_value
    session.put_task.return_value.get.side_effect = queue.Empty
    wx.on_message(bot, message('bob', text, 'ctx'), router=router)
    finish()
    session.command.assert_not_called()
    session.put_task.assert_called_once_with(text, source='wechat', prompt_capabilities=(wx.PROMPT_CAPABILITY_FILE_DELIVERY,))
    session.abort.assert_called_once_with()
    assert 'timeout' in bot.send_text.call_args.args[1]
    assert bot.send_text.call_args.kwargs['context_token'] == 'ctx'


def test_polling_deduplicates_by_conversation_not_bare_message_id(monkeypatch):
    bot = wx.WxBotClient(token='test')
    alice = message('alice', 'first', 'a', message_id=42)
    bob = message('bob', 'second', 'b', message_id=42)
    updates = Mock(side_effect=[[alice, alice, bob], KeyboardInterrupt])
    monkeypatch.setattr(bot, 'get_updates', updates)
    received = []
    bot.run_loop(lambda bot, msg: received.append(msg))
    assert received == [alice, bob]


def test_waiting_in_a_room_uses_member_identity_and_original_reply_context(inbox, monkeypatch):
    bot, router, finish = inbox
    monkeypatch.setenv('ZA_ALLOW_GROUP_CHATS', '1')
    stream = queue.Queue()
    stream.put({'type': 'terminal', 'status': 'waiting', 'wait_id': 'wait-47',
                'data': {'question': 'Which report?'}})
    router.bind.return_value.put_task.return_value = stream
    msg = message('team@chatroom', 'make a report', 'group-token', sender_user_id='alice')
    wx.on_message(bot, msg, router=router)
    finish()

    router.bind.assert_called_once_with('team@chatroom', 'alice', group=True, message_id='')
    target, prompt = bot.send_text.call_args.args
    assert target == 'team@chatroom'
    assert 'Which report?' in prompt
    assert '/reply wait-47' in prompt
    assert bot.send_text.call_args.kwargs['context_token'] == 'group-token'


def test_side_question_can_wait_while_polling_handles_a_stop(inbox):
    bot, router, finish = inbox
    entered, release = threading.Event(), threading.Event()
    alice, bob = Mock(), Mock()
    router.bind.side_effect = lambda chat, actor, **kw: {'alice': alice, 'bob': bob}[chat]

    def side_question():
        entered.set()
        assert release.wait(3)
        return 'side answer'

    alice.prepare_command.return_value = side_question
    bob.command.return_value = 'stopping'
    try:
        wx.on_message(bot, message('alice', '/btw detail', 'ctx-side'), router=router)
        assert entered.wait(3)
        wx.on_message(bot, message('bob', '/stop', 'ctx-stop'), router=router)
        bot.send_text.assert_called_once_with('bob', 'stopping', context_token='ctx-stop')
    finally:
        release.set()
        finish()
    bot.send_text.assert_called_with('alice', 'side answer', context_token='ctx-side')


def test_side_question_captures_session_before_new_command(inbox, tmp_path, mock_config, monkeypatch):
    from dataclasses import replace

    from zero_agent.extensions.builtin.channels.shared.session_router import SessionRouter
    from zero_agent.llm.sessions import LiteLLMSession

    bot, _, _ = inbox
    mock_config.llm_backends['side'] = replace(mock_config.llm_backends['default'], name='side')
    monkeypatch.setenv('WECHAT_ALLOWED_USERS', 'alice')
    workers = []
    monkeypatch.setattr(wx.threading, 'Thread', lambda *, target, **kwargs: SimpleNamespace(
        start=lambda: workers.append(target),
    ))

    def chat(self, messages, tools=None):
        yield f"{self.name}: {self.history[-1]['content']} / {messages[-1]['content']}"

    monkeypatch.setattr(LiteLLMSession, 'chat', chat)
    with SessionRouter('wechat', 'bot', root=tmp_path, config=mock_config) as router:
        current = router.bind('alice', 'alice')
        current.command('/llm 1')
        runtime = router._runtime
        with runtime.lock:
            assert runtime.store.accept(current.session_id, current.request_id, None)
            runtime.store.finish(current.session_id, current.request_id, 'completed', history=(
                '[{"role":"user","content":"Summarize"},{"role":"assistant","content":"Saved detail"}]'
            ))
        wx.on_message(bot, message('alice', '/btw more?', 'ctx-side'), router=router)
        wx.on_message(bot, message('alice', '/new', 'ctx-new'), router=router)
        assert router.bind('alice', 'alice').session_id != current.session_id
        run_side_question, = workers
        run_side_question()

    bot.send_text.assert_has_calls([
        call('alice', '已开启新对话。', context_token='ctx-new'),
        call('alice', 'side: Saved detail / more?', context_token='ctx-side'),
    ])
