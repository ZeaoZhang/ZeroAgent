"""Channel session boundaries, observed at SDK callbacks and outbound replies."""

import asyncio
import importlib
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from zero_agent.extensions.builtin.channels import common


class Session:
    def __init__(self, workspace):
        self.workspace_dir = str(workspace)
        self.submissions = []

    def put_task(self, text, *, source, prompt_capabilities, images=None):
        self.submissions.append((source, text, prompt_capabilities))
        self.images = images
        result = queue.Queue()
        text_out = "ready [FILE:report.pdf]"
        files = common.snapshot_output_files(text_out, self.workspace_dir)
        result.put({"type": "terminal", "status": "completed", "text": text_out, "files": files or ()})
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["/reply w-1 yes", "/review staged"])
async def test_task_commands_deliver_only_from_the_bound_workspace(cmd, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report.pdf").write_bytes(b"another conversation")
    workspace = tmp_path / "session"
    workspace.mkdir()
    session = Session(workspace)
    bot = common.AgentBotMixin(router=None, user_tasks={})
    bot.output_file_fallback_dirs = (tmp_path,)
    bot.send_text = AsyncMock()
    sent = []
    bot.send_file = AsyncMock(side_effect=lambda room, path, **ctx: sent.append(
        (room, Path(path).name, Path(path).read_bytes(), ctx["msg_id"]),
    ))

    await bot.handle_command("room", cmd, session=session, msg_id="m1")

    assert session.submissions == [("chat", cmd, (common.PROMPT_CAPABILITY_FILE_DELIVERY,))]
    bot.send_text.assert_awaited_with("room", "ready", msg_id="m1")
    bot.send_file.assert_not_awaited()
    (workspace / "report.pdf").write_bytes(b"this conversation")
    await bot.run_agent("room", "report", session=session, msg_id="m2")
    assert sent == [("room", "report.pdf", b"this conversation", "m2")]
    assert not Path(bot.send_file.await_args.args[1]).exists()


def _provider(monkeypatch, name, dependency, session):
    pytest.importorskip(dependency)
    module = importlib.import_module(f"zero_agent.extensions.builtin.channels.providers.{name}_app")
    monkeypatch.setattr(module, "ALLOWED", {"alice"})
    monkeypatch.setattr(module, "channel_is_linked", lambda _: True)
    monkeypatch.setattr(common, "channel_is_linked", lambda _: True)
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "0")
    bindings = []

    class Router:
        def __init__(self, channel, account_id):
            self.account = channel, account_id

        def bind(self, chat_id, actor_id, *, group=False, message_id=""):
            bindings.append((*self.account, chat_id, actor_id, group, message_id))
            return session

    monkeypatch.setattr(module, "SessionRouter", Router)
    return module, bindings


@pytest.mark.asyncio
async def test_qq_admits_before_dedup_and_keeps_group_and_dm_distinct(monkeypatch):
    session = SimpleNamespace(command=lambda cmd: "group status" if cmd == "/status" else "stopped")
    module, bindings = _provider(monkeypatch, "qq", "botpy", session)
    monkeypatch.setattr(module, "APP_ID", "qq-bot")
    app = module.QQApp()
    api = SimpleNamespace(post_group_message=AsyncMock(), post_c2c_message=AsyncMock())
    app.client = SimpleNamespace(api=api)
    author = SimpleNamespace(member_openid="alice", user_openid="alice")
    event = SimpleNamespace(author=author, group_openid="room", content="/status", id="m")
    await app.on_message(event, is_group=True)
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    event.group_openid = None
    await app.on_message(event, is_group=True)
    event.group_openid = "room"
    author.member_openid = "mallory"
    await app.on_message(event, is_group=True)
    assert bindings == []

    author.member_openid = "alice"
    await app.on_message(event, is_group=True)
    await app.on_message(event, is_group=True)
    event.content = "/stop"
    await app.on_message(event)
    assert bindings == [
        ("qq", "qq-bot", "room", "alice", True, "m"),
        ("qq", "qq-bot", "alice", "alice", False, "m"),
    ]
    group = api.post_group_message.await_args.kwargs
    assert (group["msg_id"], group["group_openid"], group["markdown"]["content"]) == ("m", "room", "group status")
    assert api.post_c2c_message.await_args.kwargs["markdown"]["content"] == "stopped"


@pytest.mark.asyncio
async def test_dingtalk_keeps_conversation_separate_from_delivery_address(monkeypatch):
    session = SimpleNamespace(command=lambda cmd: "restored" if cmd == "/restore" else "unknown")
    module, bindings = _provider(monkeypatch, "dingtalk", "dingtalk_stream", session)
    monkeypatch.setattr(module, "CLIENT_ID", "ding-bot")
    app = module.DingTalkApp()
    app.send_text = AsyncMock()
    handler = module._DingTalkHandler(app)
    data = dict(senderStaffId="alice", msgId="m1", conversationType=2, msgtype="text", text={"content": "/restore"})
    event = SimpleNamespace(data=data)
    await handler.process(event)
    data["openConversationId"] = "room"
    await handler.process(event)
    assert bindings == []
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    await handler.process(event)
    app.send_text.assert_awaited_once_with("group:room", "restored")
    data.update(conversationType="1", conversationId="private", msgId="m2")
    await handler.process(event)
    app.send_text.assert_awaited_with("alice", "restored")
    assert bindings == [
        ("dingtalk", "ding-bot", "room", "alice", True, "m1"),
        ("dingtalk", "ding-bot", "private", "alice", False, "m2"),
    ]


@pytest.mark.asyncio
async def test_wecom_scopes_media_and_replies_to_original_frame_during_overlap(tmp_path, monkeypatch):
    session = Session(tmp_path)
    media = tmp_path / "incoming"
    media.mkdir()
    session.media_dir = str(media)
    session.command = lambda cmd: "busy"
    (tmp_path / "report.pdf").write_bytes(b"report")
    (media / "input.txt").write_bytes(b"existing")
    module, bindings = _provider(monkeypatch, "wecom", "wecom_aibot_sdk", session)
    monkeypatch.setattr(module, "BOT_ID", "wecom-bot")
    app = module.WeComApp()
    delivered = asyncio.Event()
    frame = {"from": {"userid": "alice"}, "chattype": "group", "msgid": "m1", "image": {"url": "media-url"}}
    command = {**frame, "chatid": "room", "msgid": "m2", "text": {"content": "/status"}}

    async def download(url, key):
        await app.on_text(command)
        return {"buffer": b"new", "filename": "../input.txt"}

    app.client = SimpleNamespace(
        download_file=AsyncMock(side_effect=download), reply_stream=AsyncMock(),
        upload_media=AsyncMock(return_value={"media_id": "report-id"}),
        reply_media=AsyncMock(side_effect=lambda *_: delivered.set()),
    )
    await app.on_image(frame)
    frame["chatid"] = "room"
    await app.on_image(frame)
    app.client.download_file.assert_not_awaited()
    assert bindings == []
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    await app.on_image(frame)
    await asyncio.wait_for(delivered.wait(), timeout=3)
    assert bindings == [
        ("wecom", "wecom-bot", "room", "alice", True, "m1"),
        ("wecom", "wecom-bot", "room", "alice", True, "m2"),
    ]
    assert not (tmp_path / "input.txt").exists()
    assert (media / "input.txt").read_bytes() == b"existing"
    saved, = [entry for entry in media.iterdir() if entry.name != "input.txt"]
    assert saved.read_bytes() == b"new"
    assert str(saved) in session.submissions[0][1]
    assert session.images == [str(saved)]
    app.client.reply_media.assert_awaited_once_with(frame, "file", "report-id")
    assert app.client.reply_stream.await_args.args[0] == frame


@pytest.mark.asyncio
async def test_missing_session_workspace_never_exposes_the_process_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "private.txt").write_bytes(b"secret")
    bot = common.AgentBotMixin(router=None, user_tasks={})
    bot.send_text = AsyncMock()
    bot.send_file = AsyncMock()

    await bot.send_done("chat", "ready [FILE:private.txt]", session=Session(""))

    bot.send_text.assert_awaited_once_with("chat", "ready")
    bot.send_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_admission_precedes_the_progress_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "channel_is_linked", lambda _: True)
    bot = common.AgentBotMixin(router=None, user_tasks={})
    session = Session(tmp_path)
    first_progress = asyncio.Event()
    release = asyncio.Event()

    async def send_text(chat, text, *, msg_id):
        if msg_id == "first" and text == bot.thinking_text:
            first_progress.set()
            await release.wait()

    bot.send_text = send_text
    first = asyncio.create_task(bot.run_agent("room", "first", session=session, msg_id="first"))
    try:
        await asyncio.wait_for(first_progress.wait(), timeout=3)
        await bot.run_agent("room", "second", session=session, msg_id="second")
        assert [entry[1] for entry in session.submissions] == ["first", "second"]
    finally:
        release.set()
        await first


@pytest.mark.asyncio
async def test_failed_progress_reply_does_not_drop_the_completed_attachment(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "channel_is_linked", lambda _: True)
    (tmp_path / "report.pdf").write_bytes(b"report")
    bot = common.AgentBotMixin(router=None, user_tasks={})
    bot.send_text = AsyncMock(side_effect=[OSError("Temporary transport failure"), None])
    delivered = []
    bot.send_file = AsyncMock(side_effect=lambda room, path, **ctx: delivered.append(Path(path).read_bytes()))

    await bot.run_agent("room", "prepare a report", session=Session(tmp_path))

    assert delivered == [b"report"]
    bot.send_text.assert_awaited_with("room", "ready\n\n📎 report.pdf")
    assert not Path(bot.send_file.await_args.args[1]).exists()
