"""WeCom (企业微信) Bot 前端 for ZeroAgent.

使用 wecom_aibot_sdk (WebSocket 长连接)，按会话路由消息。

支持:
- 文本/图片/文件消息处理
- 单条处理提示与最终答复
- 媒体下载/上传
- 终端 CLI (status/stop/exit)

Usage:
    python -m zero_agent.extensions.builtin.channels.providers.wecom_app
"""

from __future__ import annotations

import asyncio
import os
import select
import sys
import tempfile
import threading
from collections import deque
from datetime import datetime

from zero_agent.extensions.builtin.channels.common import (
    AgentBotMixin,
    channel_is_linked,
    ensure_single_instance,
    group_chats_allowed,
    load_keys,
    public_access,
    output_files,
    redirect_log,
    require_runtime,
    split_text,
)
from zero_agent.extensions.builtin.channels.shared.session_router import SessionRouter

try:
    from wecom_aibot_sdk import WSClient, generate_req_id
except ImportError:
    print("Please install wecom_aibot_sdk: pip install wecom_aibot_sdk")
    sys.exit(1)

_KEYS = load_keys()

# —— Config ——
BOT_ID = str(_KEYS.get("wecom_bot_id", "") or "").strip()
SECRET = str(_KEYS.get("wecom_secret", "") or "").strip()
WELCOME = str(_KEYS.get("wecom_welcome_message", "") or "").strip()
ALLOWED = {str(x).strip() for x in _KEYS.get("wecom_allowed_users", []) if str(x).strip()}
PORT = 19531
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}


# —— Helpers ——
def _ts():
    return datetime.now().strftime("%H:%M:%S")


def _tprint(*a, **kw):
    kw.setdefault("file", sys.__stdout__)
    print(*a, **kw)
    if hasattr(sys.__stdout__, "flush"):
        sys.__stdout__.flush()


class WeComApp(AgentBotMixin):
    label = "WeCom"
    source = "wecom"
    split_limit = 1200
    thinking_text = "🤔 思考中..."
    ping_interval = 0

    def __init__(self):
        super().__init__(SessionRouter(self.source, BOT_ID or None), {})
        self._allowed = ALLOWED
        self.client = None
        self._seen = deque(maxlen=1000)
        self._stats = {"received": 0, "completed": 0}

    # —— frame accept ——
    def _accept(self, frame):
        if not channel_is_linked(self.source):
            return None
        body = (
            frame.body if hasattr(frame, "body")
            else frame.get("body", frame) if isinstance(frame, dict)
            else {}
        )
        sender_id = str((body.get("from") or {}).get("userid") or "").strip()
        chat_id = str(body.get("chatid") or "").strip()
        chat_type = str(body.get("chattype") or "").strip().lower()
        is_group = chat_type == "group" or (chat_type != "single" and bool(chat_id) and chat_id != sender_id)
        if not sender_id or (is_group and not chat_id):
            return None
        if not public_access(ALLOWED) and sender_id not in ALLOWED:
            print(f"[WeCom] unauthorized: {sender_id}")
            return None
        if is_group and not group_chats_allowed():
            print(f"[WeCom] group chat disabled: {chat_id}")
            return None
        chat_id = chat_id or sender_id
        msg_id = str(body.get("msgid") or "")
        key = (is_group, chat_id, sender_id, msg_id)
        if msg_id and key in self._seen:
            return None
        session = self.router.bind(chat_id, sender_id, group=is_group, message_id=msg_id)
        if msg_id:
            self._seen.append(key)
        self._stats["received"] += 1
        return body, sender_id, chat_id, session

    async def _save_media(self, url, aes_key, default_name, media_dir):
        if not media_dir:
            raise ValueError("Missing session media directory")
        result = await self.client.download_file(url, aes_key or None)
        buf = result["buffer"]
        name = str(result.get("filename") or default_name).replace("\\", "/")
        fname = os.path.basename(name)
        if fname in ("", ".", ".."):
            fname = "attachment"
        path = os.path.join(media_dir, fname)
        try:
            target = open(path, "xb")
        except FileExistsError:
            target = tempfile.NamedTemporaryFile(dir=media_dir, suffix=os.path.splitext(fname)[1], delete=False)
            path = target.name
        with target as f:
            f.write(buf)
        _tprint(f"[{_ts()}] 💾 Saved: {path} ({len(buf)} bytes)")
        return path

    # —— send ——
    async def send_text(self, chat_id, content, *, frame=None, **_):
        if not self.client or frame is None:
            return
        for part in split_text(content, self.split_limit):
            await self.client.reply_stream(frame, generate_req_id("stream"), part, finish=True)

    async def send_media(self, chat_id, file_path, *, frame=None):
        if not self.client or not os.path.isfile(file_path):
            return
        ext = os.path.splitext(file_path)[1].lower()
        media_type = "image" if ext in IMAGE_EXTS else "file"
        with open(file_path, "rb") as f:
            data = f.read()
        try:
            result = await self.client.upload_media(
                data, type=media_type, filename=os.path.basename(file_path),
            )
            if frame is not None:
                await self.client.reply_media(frame, media_type, result["media_id"])
            else:
                await self.client.send_media_message(chat_id, media_type, result["media_id"])
            _tprint(f"[{_ts()}] 📤 Sent {media_type}: {os.path.basename(file_path)}")
        except Exception as e:
            print(f"[WeCom] send_media error: {e}")
            await self.send_text(chat_id, f"📎 {os.path.basename(file_path)}（发送失败: {e}）", frame=frame)

    async def send_done(self, chat_id, raw_text, *, session=None, display_text=None,
                        files=None, **ctx):
        self._stats["completed"] += 1
        if session is None:
            session = self.router.bind(chat_id, chat_id)
        with output_files(raw_text, session, files) as attachments:
            body = self._done_text(raw_text, display_text, ())
            if body and (not attachments or body != "..."):
                await self.send_text(chat_id, body, **ctx)
            for path in attachments:
                await self.send_media(chat_id, path, **ctx)

    # —— message handlers ——
    async def on_text(self, frame):
        parsed = self._accept(frame)
        if not parsed:
            return
        body, sender_id, chat_id, session = parsed
        content = str((body.get("text", {}) or {}).get("content", "") or "").strip()
        if not content:
            return
        _tprint(f"[{_ts()}] 📩 {sender_id}: {content}")
        if content.startswith("/"):
            _tprint(f"[{_ts()}] 🔧 命令 {content} from {sender_id}")
            return await self.handle_command(chat_id, content, session=session, frame=frame)
        asyncio.create_task(self.run_agent(chat_id, content, session=session, frame=frame))

    async def _on_media(self, frame, key, icon):
        parsed = self._accept(frame)
        if not parsed:
            return
        body, sender_id, chat_id, session = parsed
        info = body.get(key) or {}
        url = info.get("url", "")
        if not url:
            return
        fname = info.get("file_name") or info.get("filename") or ""
        msgid = str(body.get("msgid") or "x")[:16]
        default = f"img_{msgid}.jpg" if key == "image" else (fname or f"file_{msgid}")
        try:
            _tprint(f"[{_ts()}] {icon} {key.title()} from {sender_id}" + (f": {fname}" if fname else ""))
            path = await self._save_media(url, info.get("aeskey", ""), default, session.media_dir)
            label = "一张图片" if key == "image" else f"文件 {os.path.basename(path)}"
            asyncio.create_task(
                self.run_agent(
                    chat_id, f"[用户发送了{label}, 已保存到: {path}]", session=session, frame=frame,
                    images=[path] if key == "image" else None,
                )
            )
        except Exception as e:
            print(f"[WeCom] on_{key} error: {e}")
            await self.send_text(chat_id, f"❌ {key}处理失败: {e}", frame=frame)

    async def on_image(self, frame):
        await self._on_media(frame, "image", "🖼️")

    async def on_file(self, frame):
        await self._on_media(frame, "file", "📎")

    # —— lifecycle ——
    async def on_enter_chat(self, frame):
        if not channel_is_linked(self.source):
            return
        if WELCOME and self.client:
            try:
                await self.client.reply_welcome(
                    frame, {"msgtype": "text", "text": {"content": WELCOME}},
                )
            except Exception as e:
                print(f"[WeCom] welcome error: {e}")

    async def on_connected(self, *_):
        _tprint("[WeCom] connected")

    async def on_authenticated(self, *_):
        _tprint("[WeCom] authenticated, 等待消息中...\n")

    async def on_disconnected(self, *_):
        _tprint("[WeCom] disconnected")

    async def on_error(self, frame):
        _tprint(f"[WeCom] error: {frame}")

    # —— Terminal CLI ——
    def _terminal_loop(self):
        while True:
            try:
                if not select.select([sys.stdin], [], [], 1.0)[0]:
                    continue
                cmd = sys.stdin.readline().strip()
            except Exception:
                break
            if not cmd:
                continue
            op = cmd.split(maxsplit=1)[0].lower()
            if op == "help":
                _tprint("  status        — 查看状态")
                _tprint("  stop [request_id] — 停止或撤回任务")
                _tprint("  exit          — 退出进程")
            elif op == "status":
                _tprint(
                    f"[{_ts()}] 📊 收到 {self._stats['received']} 条 | "
                    f"完成 {self._stats['completed']} 条 | 活跃 {len(self.user_tasks)}"
                )
                for uid, session in list(self.user_tasks.values()):
                    _tprint(f"  ├ {session.request_id} ({uid})")
                _tprint(f"  允许: {', '.join(sorted(self._allowed))}")
            elif op == "stop":
                parts = cmd.split(None, 1)
                tasks = list(self.user_tasks.values())
                if len(parts) > 1:
                    tasks = [(uid, session) for uid, session in tasks if session.request_id == parts[1]]
                if not tasks:
                    _tprint("  没有活跃任务")
                elif len(tasks) == 1:
                    _, session = tasks[0]
                    _tprint(f"  ⏹️ {session.request_id}: {session.abort()}")
                else:
                    _tprint("  多个任务, 请指定: stop <request_id>")
                    for uid, session in tasks:
                        _tprint(f"  ├ {session.request_id} ({uid})")
            elif op == "exit":
                _tprint(f"[{_ts()}] 👋 退出...")
                self.router.close()
                os._exit(0)
            else:
                _tprint("  可用命令: help | status | stop | exit")

    async def start(self, client=None):
        self.client = client or WSClient(
            BOT_ID, SECRET, reconnect_interval=1000,
            max_reconnect_attempts=-1, heartbeat_interval=30000,
        )
        for ev, fn in {
            "connected": self.on_connected,
            "authenticated": self.on_authenticated,
            "disconnected": self.on_disconnected,
            "error": self.on_error,
            "message.text": self.on_text,
            "message.image": self.on_image,
            "message.file": self.on_file,
            "event.enter_chat": self.on_enter_chat,
        }.items():
            self.client.on(ev, fn)
        _tprint("[WeCom] starting ...")
        await self.client.connect()
        while True:
            await asyncio.sleep(1)


# —— Main ——
if __name__ == "__main__":
    _LOCK = ensure_single_instance(PORT, "WeCom")
    app = WeComApp()
    require_runtime(
        app.router,
        "WeCom",
        wecom_bot_id=BOT_ID,
        wecom_secret=SECRET,
        wecom_allowed_users=ALLOWED,
    )
    redirect_log("wecomapp.log", "WeCom", ALLOWED)
    _tprint("\n═══════════════════════════════════════════")
    _tprint("  企业微信 Agent  (长连接模式)")
    _tprint(f"  端口锁: {PORT} | 允许用户: {', '.join(sorted(ALLOWED))}")
    _tprint("═══════════════════════════════════════════")
    _tprint("  终端命令:  help | status | stop | exit")

    threading.Thread(target=app._terminal_loop, daemon=True).start()
    asyncio.run(app.start())
