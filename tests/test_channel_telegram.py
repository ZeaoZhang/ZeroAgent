"""Telegram updates at the SDK / channel-session boundary (no network)."""

from __future__ import annotations

import asyncio
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytestmark = pytest.mark.asyncio

from zero_agent.extensions.builtin.channels.common import snapshot_output_files


@pytest.fixture
def tg(monkeypatch):
    pytest.importorskip("telegram")
    from zero_agent.extensions.builtin.channels.providers import telegram_app

    monkeypatch.setattr(telegram_app, "channel_is_linked", lambda _: True)
    monkeypatch.setattr(telegram_app, "ALLOWED", {"7", "8"})
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    monkeypatch.setattr(telegram_app, "router", Mock())
    return telegram_app


def _update(text="hello", *, chat_id=-10, actor=7, topic=42, message_id=15):
    chat = SimpleNamespace(id=chat_id, type="private" if chat_id == actor else "supergroup")
    msg = SimpleNamespace(
        text=text, chat=chat, message_id=message_id, message_thread_id=topic,
        reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
        reply_text_draft=AsyncMock(), reply_document=AsyncMock(),
    )
    return SimpleNamespace(message=msg, effective_chat=chat, effective_user=SimpleNamespace(id=actor))


def _press(data, **kwargs):
    update = _update(message_id=16, **kwargs)
    update.callback_query = SimpleNamespace(
        id="button-press", data=data, message=update.message, answer=AsyncMock(),
        edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock(),
    )
    update.message = None
    return update


async def _deliver(handler, update):
    streams = []
    context = SimpleNamespace(application=SimpleNamespace(create_task=streams.append))
    await handler(update, context)
    await asyncio.gather(*streams)


def _events(*items):
    events = queue.Queue()
    for item in items:
        events.put(item)
    return events


def _done(text="finished", **kwargs):
    return {"type": "terminal", "status": "completed", "text": text, **kwargs}


def _session(workspace, *, sid="original", actor=7):
    return SimpleNamespace(
        session_id=sid, actor_id=str(actor), workspace_dir=str(workspace),
        put_task=Mock(return_value=_events(_done())), command=Mock(return_value="idle"),
        list_llms=lambda: [(0, "First", True), (1, "Second", False)],
    )


async def test_concurrent_streams_keep_their_original_chat_files_and_markdown(tg, tmp_path):
    sessions = []
    for name in ("one", "two"):
        workspace = tmp_path / name
        workspace.mkdir()
        (workspace / "answer.pdf").write_text(name, encoding="utf-8")
        session = _session(workspace, sid=name)
        raw = "[FILE:answer.pdf] [FILE:../secret]"
        session.put_task.return_value = _events(
            _done(raw, summary=f"**{name}**!", files=snapshot_output_files(raw, workspace)),
        )
        sessions.append(session)
    (tmp_path / "secret").write_text("outside", encoding="utf-8")
    tg.router.bind.side_effect = sessions
    uploads = []
    streams = []
    ctx = SimpleNamespace(application=SimpleNamespace(create_task=streams.append))
    messages = []
    for i in (7, 8):
        update = _update(actor=i, chat_id=i, topic=None)
        update.message.reply_document.side_effect = lambda fp, i=i: uploads.append((i, fp.read()))
        await tg.handle_msg(update, ctx)
        messages.append(update.message)
    await asyncio.gather(*streams)

    assert sorted(uploads) == [(7, b"one"), (8, b"two")]
    for msg, name in zip(messages, ("one", "two")):
        assert msg.reply_text_draft.await_count >= 1
        assert "private" not in str(msg.reply_text_draft.await_args_list)
        msg.reply_text.assert_awaited_once_with(f"*{name}*\\!", parse_mode="MarkdownV2")


@pytest.mark.parametrize("incoming, task", [
    ("/review", "/review"),
    ("/REVIEW@MyBot src/MyFile.py", "/review src/MyFile.py"),
    ("/reply@MyBot W7 Keep Case", "/reply W7 Keep Case"),
])
async def test_task_commands_use_the_group_topic_stream(tg, tmp_path, incoming, task):
    session = tg.router.bind.return_value = _session(tmp_path)
    update = _update(incoming)
    await _deliver(tg.handle_command, update)

    args, kwargs = tg.router.bind.call_args
    assert tuple(map(str, args)) == ("-10", "7")
    assert kwargs["group"] is True
    assert str(kwargs["topic"]) == "42"
    assert str(kwargs["message_id"]) == "15"
    session.command.assert_not_called()
    session.put_task.assert_called_once_with(
        task, source="telegram", prompt_capabilities=(tg.PROMPT_CAPABILITY_FILE_DELIVERY,),
    )
    live = update.message.reply_text.return_value
    live.edit_text.assert_awaited_once_with("finished", parse_mode="MarkdownV2")


@pytest.mark.parametrize("cmd", [
    "/status", "/stop", "/abort", "/new", "/restore", "/continue 2", "/cancel", "/llm 1", "/btw Question",
])
async def test_control_replies_are_the_session_decision(tg, tmp_path, cmd):
    session = tg.router.bind.return_value = _session(tmp_path)
    session.command.return_value = "Denied"
    update = _update(cmd)
    await _deliver(tg.handle_command, update)
    session.command.assert_called_once_with(cmd)
    session.put_task.assert_not_called()
    assert update.message.reply_text.await_args.args == ("Denied",)


async def test_group_without_conversation_id_never_becomes_a_private_chat(tg):
    update = _update("/new", chat_id=None)
    await _deliver(tg.handle_command, update)
    tg.router.bind.assert_not_called()


async def test_only_a_personal_sender_can_bind_a_request(tg, monkeypatch):
    monkeypatch.setattr(tg, "ALLOWED", {"*"})
    update = _update()
    update.message.sender_chat = update.effective_chat
    await _deliver(tg.handle_msg, update)
    tg.router.bind.assert_not_called()
    update.message.reply_text.assert_awaited_once_with("no")


@pytest.mark.parametrize("photo", [False, True])
async def test_incoming_media_uses_event_directory_and_original_caption(tg, tmp_path, photo):
    session = tg.router.bind.return_value = _session(tmp_path)
    directory = tmp_path / "media" / "event"
    directory.mkdir(parents=True)
    session.media_dir = str(directory)
    downloads = []

    async def download(path):
        path = Path(path)
        assert path.parent == directory
        downloads.append(path)
        path.write_bytes(b"input")

    attachment = SimpleNamespace(
        file_unique_id="../../id", file_name="../../report.pdf",
        get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)),
    )
    update = _update()
    msg = update.message
    msg.photo = [attachment] if photo else []
    msg.document = None if photo else attachment
    msg.caption = "Read Me"
    await _deliver(tg.handle_photo, update)
    path, = downloads
    assert path.suffix == (".jpg" if photo else ".pdf")
    prompt = session.put_task.call_args.args[0]
    assert str(path.relative_to(tmp_path)) in prompt and "Read Me" in prompt
    assert tg.router.bind.call_count == 1


@pytest.mark.parametrize("multi", [False, True])
async def test_ask_button_is_single_use_bound_to_actor_and_exact_wait(tg, tmp_path, multi):
    owner = _session(tmp_path)
    owner.put_task.return_value = _events({
        "type": "terminal", "status": "waiting", "wait_id": "W9",
        "data": {"question": "Multi-select" if multi else "Pick", "candidates": ["A", "B"]},
    })
    tg.router.bind.return_value = owner
    update = _update()
    await _deliver(tg.handle_msg, update)
    menu = update.message.reply_text.await_args
    assert "/reply W9" in menu.args[0]
    rows = menu.kwargs["reply_markup"].inline_keyboard
    data = rows[1][0].callback_data

    for wrong in (_session(tmp_path, actor=8), _session(tmp_path, sid="new")):
        tg.router.bind.return_value = wrong
        bad = _press(data, actor=int(wrong.actor_id))
        await _deliver(tg.handle_ask_callback, bad)
        wrong.put_task.assert_not_called()
        bad.callback_query.edit_message_reply_markup.assert_not_awaited()
        bad.callback_query.edit_message_text.assert_not_awaited()

    reply = tg.router.bind.return_value = _session(tmp_path)
    if multi:
        for index in (1, 0):
            await _deliver(tg.handle_ask_callback, _press(rows[index][0].callback_data))
        reply.put_task.assert_not_called()
        data = rows[2][0].callback_data
    await _deliver(tg.handle_ask_callback, _press(data))
    await _deliver(tg.handle_ask_callback, _press(data))
    owner.put_task.assert_called_once()
    reply.put_task.assert_called_once_with(
        "/reply W9 A; B" if multi else "/reply W9 B",
        source="telegram", prompt_capabilities=(tg.PROMPT_CAPABILITY_FILE_DELIVERY,),
    )


async def test_llm_button_reauthorizes_without_consuming_another_users_menu(tg, tmp_path, monkeypatch):
    owner = tg.router.bind.return_value = _session(tmp_path)
    update = _update("/llm")
    await _deliver(tg.handle_command, update)
    menu = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    data = menu[1][0].callback_data
    tg.router.bind.reset_mock()
    await _deliver(tg.handle_llm_callback, _press(data, actor=9))
    with monkeypatch.context() as patch:
        patch.delenv("ZA_ALLOW_GROUP_CHATS")
        await _deliver(tg.handle_llm_callback, _press(data))
    tg.router.bind.assert_not_called()

    for wrong in (_session(tmp_path, actor=8), _session(tmp_path, sid="new")):
        tg.router.bind.return_value = wrong
        bad = _press(data, actor=int(wrong.actor_id))
        await _deliver(tg.handle_llm_callback, bad)
        wrong.command.assert_not_called()
        bad.callback_query.edit_message_text.assert_not_awaited()

    current = tg.router.bind.return_value = _session(tmp_path)
    current.command.return_value = "Denied"
    current.llm_no = 0
    denied = _press(data)
    await _deliver(tg.handle_llm_callback, denied)
    denied.callback_query.answer.assert_awaited_once_with("Denied", show_alert=True)
    denied.callback_query.edit_message_text.assert_not_awaited()
    current.command.return_value = "Switched to Second"
    current.llm_no = 1
    current.get_llm_name = lambda: "Second"
    valid = _press(data)
    await _deliver(tg.handle_llm_callback, valid)
    assert "Second" in valid.callback_query.edit_message_text.await_args.args[0]
    await _deliver(tg.handle_llm_callback, _press(data))
    assert [call.args[0] for call in current.command.call_args_list] == ["/llm 1", "/llm 1"]
    owner.command.assert_not_called()


async def test_reply_chain_in_non_forum_group_is_still_the_group_session(tg, tmp_path):
    tg.router.bind.return_value = _session(tmp_path)
    update = _update("/status", topic=16)
    update.message.is_topic_message = None
    await _deliver(tg.handle_command, update)
    assert tg.router.bind.call_args.kwargs["topic"] == ""


async def test_new_question_expires_old_buttons_in_the_same_session(tg, tmp_path):
    session = tg.router.bind.return_value = _session(tmp_path)
    buttons = []
    for wait_id in ("old", "new"):
        session.put_task.return_value = _events({
            "type": "terminal", "status": "waiting", "wait_id": wait_id,
            "data": {"question": "Pick", "candidates": ["Only"]},
        })
        update = _update("ask" if not buttons else "/reply old answer")
        await _deliver(tg.handle_msg if not buttons else tg.handle_command, update)
        menu = update.message.reply_text.await_args.kwargs["reply_markup"]
        buttons.append(menu.inline_keyboard[0][0].callback_data)
    session.put_task.return_value = _events(_done())
    expired = _press(buttons[0])
    await _deliver(tg.handle_ask_callback, expired)
    expired.callback_query.answer.assert_awaited_once_with("菜单已过期")
    assert session.put_task.call_count == 2
    await _deliver(tg.handle_ask_callback, _press(buttons[1]))
    assert session.put_task.call_args.args == ("/reply new Only",)
