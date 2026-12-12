"""Session-scoped behavior at the Feishu and Discord message boundaries."""

import asyncio
import json
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zero_agent.extensions.builtin.channels import common


@pytest.fixture
def feishu(monkeypatch):
    pytest.importorskip("lark_oapi")
    from zero_agent.extensions.builtin.channels.providers import feishu_app as fs

    monkeypatch.setattr(fs, "channel_is_linked", lambda _: True)
    monkeypatch.setattr(common, "channel_is_linked", lambda _: True)
    monkeypatch.setattr(fs, "PUBLIC_ACCESS", False)
    monkeypatch.setattr(fs, "ALLOWED_USERS", {"alice"})
    monkeypatch.setattr(fs, "_SEEN_MESSAGES", {})
    return fs


@pytest.mark.asyncio
async def test_feishu_overlapping_turns_patch_only_their_own_card(feishu, tmp_path, monkeypatch):
    cards = {}
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    started = set()
    start_card = feishu._TaskCard.start

    def start(card):
        start_card(card)
        loop.call_soon_threadsafe(mark_started, card.rid)

    def mark_started(recipient):
        started.add(recipient)
        if started == {"A", "B"}:
            ready.set()

    monkeypatch.setattr(feishu._TaskCard, "start", start)

    def create(recipient, payload, kind, target):
        assert (kind, target) == ("interactive", "chat_id")
        cards[recipient] = [json.loads(payload)]
        return f"card:{recipient}"

    def patch(message_id, payload):
        cards[message_id.removeprefix("card:")].append(json.loads(payload))
        return True

    monkeypatch.setattr(feishu, "_send_raw", create)
    monkeypatch.setattr(feishu, "_patch_card", patch)
    app = feishu.FeishuApp(Mock(), {})
    streams = {key: Queue() for key in ("A", "B")}
    hooks = {}

    def submit(text, *, on_turn, **kwargs):
        hooks[text] = on_turn
        return streams[text]

    tasks = []
    for key in streams:
        session = SimpleNamespace(session_id=key, workspace_dir=str(tmp_path), put_task=submit)
        tasks.append(asyncio.create_task(app.run_agent(key, key, receive_id_type="chat_id", session=session)))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        hooks["B"]({"summary": "intermediate"})
        assert len(cards["A"]) == 1
        assert "正在处理" in cards["B"][1]["body"]["elements"][0]["content"]
        hooks["A"]({"summary": "also intermediate"})
    finally:
        streams["A"].put({"type": "terminal", "status": "completed", "summary": "Final A", "text": "raw"})
        streams["B"].put({"type": "terminal", "status": "waiting", "wait_id": "w2", "text": "Choose B"})
        await asyncio.gather(*tasks)
    assert "正在处理" in cards["A"][1]["body"]["elements"][0]["content"]
    assert cards["A"][-1]["body"]["elements"][-1]["content"] == "Final A"
    waiting = cards["B"][-1]["body"]["elements"][0]["content"]
    assert "Choose B" in waiting and "/reply w2" in waiting


@pytest.mark.asyncio
async def test_feishu_authorizes_before_downloading_and_keeps_both_post_images(feishu, tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    result = Queue()
    result.put({"type": "terminal", "status": "completed", "summary": "received"})
    session = SimpleNamespace(
        session_id="s", workspace_dir=str(tmp_path), media_dir=str(media), put_task=Mock(return_value=result),
    )
    bind = Mock(return_value=session)
    monkeypatch.setattr(feishu.router, "bind", bind)
    download = Mock(side_effect=lambda mid, key: (key.encode(), "../photo.jpg"))
    monkeypatch.setattr(feishu, "_download_image_sync", download)
    monkeypatch.setattr(feishu, "_send_raw", Mock(return_value="card"))
    monkeypatch.setattr(feishu, "_patch_card", Mock(return_value=True))
    pending = []
    monkeypatch.setattr(feishu, "threading", SimpleNamespace(
        Thread=lambda *, target, args, daemon: SimpleNamespace(start=lambda: pending.append(args[0]))
    ))
    message = SimpleNamespace(
        chat_id="group", chat_type="group", message_id="blocked", message_type="post",
        content=json.dumps({"content": [[{"tag": "img", "image_key": k} for k in ("one", "two")]]}),
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="alice"))
    event = SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))
    monkeypatch.delenv("ZA_ALLOW_GROUP_CHATS", raising=False)
    feishu.handle_message(event)
    bind.assert_not_called()
    download.assert_not_called()
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    message.message_id = "accepted"
    feishu.handle_message(event)
    feishu.handle_message(event)
    await asyncio.gather(*pending)
    bind.assert_called_once_with("group", "alice", group=True, message_id="accepted")
    images = [Path(p) for p in session.put_task.call_args.kwargs["images"]]
    assert [p.parent for p in images] == [media, media]
    assert [p.read_bytes() for p in images] == [b"one", b"two"]


@pytest.mark.asyncio
async def test_discord_mention_attachment_reply_and_exit_share_the_channel_not_the_actor(tmp_path, monkeypatch):
    pytest.importorskip("discord")
    from zero_agent.extensions.builtin.channels.providers import discord_app as dc

    monkeypatch.setattr(dc, "ACTIVE_FILE", str(tmp_path / "active.json"))
    monkeypatch.setattr(dc, "ALLOWED", {"42", "43"})
    monkeypatch.setattr(dc, "channel_is_linked", lambda _: True)
    monkeypatch.setattr(common, "channel_is_linked", lambda _: True)
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    bot = SimpleNamespace(id=8, mentioned_in=lambda m: "<@8>" in m.content)
    monkeypatch.setattr(dc.discord.Client, "user", bot)
    stream = Queue()
    stream.put({"type": "terminal", "status": "completed", "summary": "received"})
    media = tmp_path / "incoming"
    media.mkdir()
    session = SimpleNamespace(
        session_id="channel", media_dir=str(media), workspace_dir=str(tmp_path),
        put_task=Mock(return_value=stream), command=Mock(return_value="stopping"),
    )
    bind = Mock(return_value=session)
    factory = Mock(return_value=SimpleNamespace(bind=bind))
    monkeypatch.setattr(dc, "SessionRouter", factory)
    monkeypatch.setattr(dc, "require_runtime", Mock())
    app = dc.DiscordApp()
    await app.client.setup_hook()
    await app.client.setup_hook()
    factory.assert_called_once_with("discord", 8)
    channel = SimpleNamespace(id=123, send=AsyncMock())
    message = SimpleNamespace(
        id=10, author=SimpleNamespace(id=42, bot=False), guild=object(), channel=channel,
        content="ignored", attachments=[],
    )
    await app.client.on_message(message)
    bind.assert_not_called()
    message.content = "<@8> /reply w1 here"
    message.attachments = [SimpleNamespace(id=20, filename="../photo.png", save=AsyncMock())]
    monkeypatch.delenv("ZA_ALLOW_GROUP_CHATS")
    await app.client.on_message(message)
    bind.assert_not_called()
    message.attachments[0].save.assert_not_awaited()
    monkeypatch.setenv("ZA_ALLOW_GROUP_CHATS", "1")
    await app.client.on_message(message)
    await asyncio.gather(*app.background_tasks)
    path = Path(message.attachments[0].save.await_args.args[0])
    assert path.parent == media
    assert session.put_task.call_args.args[0] == f"/reply w1 here\n[附件: {path}]"
    assert session.put_task.call_args.kwargs["images"] == [str(path)]
    channel.send.assert_any_await("received")
    message.author = SimpleNamespace(id=43, bot=False)
    message.id, message.content, message.attachments = 11, "/status", []
    await app.client.on_message(message)
    message.id, message.content = 12, "退出频道"
    await app.client.on_message(message)
    message.id, message.content = 13, "/new"
    await app.client.on_message(message)
    assert [c.args[0] for c in session.command.call_args_list] == ["/status", "/stop"]
    assert [(str(c.args[0]), str(c.args[1]), c.kwargs["group"], str(c.kwargs["message_id"]))
            for c in bind.call_args_list] == [
        ("123", "42", True, "10"), ("123", "43", True, "11"), ("123", "43", True, "12"),
    ]


@pytest.mark.asyncio
async def test_feishu_timeout_aborts_bound_request_and_falls_back_to_text(feishu, monkeypatch):
    stream = Queue()
    stream.put({"type": "chunk", "text": "partial"})
    request = SimpleNamespace(put_task=Mock(return_value=stream), abort=Mock())
    monkeypatch.setattr(feishu, "AGENT_TIMEOUT_SEC", 0)
    monkeypatch.setattr(feishu, "_send_raw", Mock(return_value="card"))
    monkeypatch.setattr(feishu, "_patch_card", Mock(return_value=False))
    fallback = Mock()
    monkeypatch.setattr(feishu, "send_message", fallback)
    app = feishu.FeishuApp(Mock(), {})
    await app.run_agent("alice", "/review", session=request)
    request.abort.assert_called_once_with()
    request.put_task.call_args.kwargs["on_turn"]({"summary": "late progress"})
    feishu._patch_card.assert_called_once()
    assert fallback.call_args.args[0] == "alice"
    assert "任务超时" in fallback.call_args.args[1]
