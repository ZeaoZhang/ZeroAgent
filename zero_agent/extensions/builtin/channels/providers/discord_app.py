"""Discord Bot 前端 for ZeroAgent.

使用 discord.py 库。通过 SessionRouter 隔离频道和私信的会话。

Usage:
    python -m zero_agent.extensions.builtin.channels.providers.discord_app
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict

_PROJECT_ROOT =os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
_TEMP_DIR = os.path.join(_PROJECT_ROOT, "temp")
ACTIVE_FILE = os.path.join(_TEMP_DIR, "discord_active_channels.json")
ACTIVE_TTL_SECONDS = 30 * 24 * 3600
EXIT_CHANNEL_TEXTS = {"退出该频道", "退出此频道", "退出频道"}
EXIT_THREAD_TEXTS = {"退出该子区", "退出此子区", "退出子区"}

from zero_agent.extensions.builtin.channels.shared.session_router import ChannelSession, SessionRouter
from zero_agent.extensions.builtin.channels.common import (
    AgentBotMixin,
    IMAGE_EXTS,
    channel_is_linked,
    clean_reply,
    ensure_single_instance,
    group_chats_allowed,
    load_keys,
    public_access,
    redirect_log,
    require_runtime,
    output_files,
    split_text,
    strip_files,
)

_KEYS = load_keys()
BOT_TOKEN = str(_KEYS.get("discord_bot_token", "") or "").strip()
ALLOWED = {str(x).strip() for x in _KEYS.get("discord_allowed_users", []) if str(x).strip()}

try:
    import discord
except ImportError:
    print("Please install discord.py: pip install discord.py")
    sys.exit(1)


def _strip_discord_transcript(text):
    """Hide LLM/tool transcript noise while preserving the final natural reply."""
    text = text or ""
    text = re.sub(
        r"^\s*\*?\*?LLM Running \(Turn \d+\) \.\.\.\*?\*?\s*$", "", text, flags=re.M
    )
    text = re.sub(
        r"^\s*🛠️\s+.*?(?=^\s*(?:\*?\*?LLM Running|<summary>|$))",
        "", text, flags=re.M | re.DOTALL,
    )
    text = re.sub(r"^\s*(?:✅|❌|ERR|STDOUT|PAT\b|RC\b).*?$", "", text, flags=re.M)
    text = re.sub(r"<tool_use>.*?</tool_use>", "", text, flags=re.DOTALL)
    text = clean_reply(text)
    return strip_files(text).strip()


def _display_done_text(text):
    body = _strip_discord_transcript(text)
    if body and body != "...":
        return body
    summaries = re.findall(r"<summary>\s*(.*?)\s*</summary>", text or "", flags=re.DOTALL)
    if summaries:
        return re.sub(r"\s+", " ", summaries[-1]).strip() or "..."
    return "..."


class DiscordApp(AgentBotMixin):
    """Discord Bot 前端, 使用 AgentBotMixin 和 SessionRouter.

    频道激活机制: @mention 激活, 30 天 TTL, 支持 "退出频道" 手动取消.

    Attributes:
        client: discord.Client 实例.
        background_tasks: 后台 asyncio Task 集合, 防止被 GC 回收.
        _channel_cache: 已解析的 Discord 频道缓存 (LRU, 上限 500).
        _active_channels: 活跃频道字典 {chat_id: {last_seen}}.
    """

    label = "Discord"
    source = "discord"
    split_limit = 1900

    def __init__(self):
        """配置 discord.py Intents 和事件回调，登录后取得 bot ID。"""
        self.router = None

        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.dm_messages = True
        proxy = str(_KEYS.get("proxy", "") or "").strip() or None
        self.client = discord.Client(intents=intents, proxy=proxy)
        self.background_tasks = set()
        # LRU 缓存: Discord channel 对象 (上限 500)
        self._channel_cache = OrderedDict()
        self._active_channels = self._load_active_channels()
        self._active_lock = threading.Lock()

        @self.client.event
        async def setup_hook():
            # discord.py supplies the stable bot ID after login, before gateway events.
            if self.router is None:
                self._setup_runtime(self.client.user.id)

        @self.client.event
        async def on_ready():
            """Bot 就绪回调."""
            print(f"[Discord] bot ready: {self.client.user} ({self.client.user.id})")

        @self.client.event
        async def on_message(message):
            """消息回调, 转发到 _handle_message."""
            await self._handle_message(message)

    def _setup_runtime(self, bot_id):
        router = SessionRouter(self.source, bot_id)
        require_runtime(router, self.label, discord_bot_token=BOT_TOKEN, discord_allowed_users=ALLOWED)
        super().__init__(router, {})

    def _chat_id(self, message):
        """从消息对象提取会话标识.

        Args:
            message: discord.Message 实例.

        Returns:
            "dm:{user_id}" 格式 (私信) 或 "ch:{channel_id}" 格式 (频道).
        """
        if isinstance(message.channel, discord.DMChannel):
            return f"dm:{message.author.id}"
        return f"ch:{message.channel.id}"

    def _load_active_channels(self):
        """从 JSON 文件加载活跃频道列表, 自动清理过期条目.

        Returns:
            {chat_id: {last_seen}} 字典.
        """
        try:
            with open(ACTIVE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            now = time.time()
            active = {}
            for chat_id, item in data.items():
                if not str(chat_id).startswith("ch:") or not isinstance(item, dict):
                    continue
                last_seen = float(item.get("last_seen") or 0)
                # 只保留 TTL 内的频道
                if now - last_seen <= ACTIVE_TTL_SECONDS:
                    active[str(chat_id)] = {"last_seen": last_seen}
            return active
        except FileNotFoundError:
            return {}
        except Exception as e:
            print(f"[Discord] failed to load active channels: {e}")
            return {}

    def _save_active_channels(self):
        """原子写入活跃频道到 JSON 文件 (先写临时文件再 replace)."""
        try:
            os.makedirs(os.path.dirname(ACTIVE_FILE), exist_ok=True)
            tmp = ACTIVE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._active_channels, f, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, ACTIVE_FILE)
        except Exception as e:
            print(f"[Discord] failed to save active channels: {e}")

    def _is_active_channel(self, chat_id, now=None):
        """检查频道是否在激活期内, 过期自动清理.

        Args:
            chat_id: 频道标识 ("ch:xxx").
            now: 当前时间戳, 默认 time.time().

        Returns:
            True 如果频道活跃且未过期.
        """
        now = now or time.time()
        with self._active_lock:
            item = self._active_channels.get(chat_id)
            if not item:
                return False
            if now - float(item.get("last_seen") or 0) > ACTIVE_TTL_SECONDS:
                self._active_channels.pop(chat_id, None)
                self._save_active_channels()
                print(f"[Discord] channel expired: {chat_id}")
                return False
            return True

    def _touch_active_channel(self, chat_id, now=None):
        """更新频道的最后活跃时间.

        仅对 guild 频道生效, DM 不需要激活跟踪.

        Args:
            chat_id: 频道标识.
            now: 时间戳.
        """
        if not chat_id.startswith("ch:"):
            return
        with self._active_lock:
            self._active_channels[chat_id] = {"last_seen": float(now or time.time())}
            self._save_active_channels()

    def _deactivate_channel(self, chat_id):
        """手动取消激活频道.

        Args:
            chat_id: 频道标识.

        Returns:
            True 如果频道之前是活跃的.
        """
        with self._active_lock:
            changed = self._active_channels.pop(chat_id, None) is not None
            self._save_active_channels()
        return changed

    async def _download_attachments(self, message, session: ChannelSession):
        """下载消息中的附件到当前消息的媒体目录.

        Args:
            message: discord.Message 实例.

        Returns:
            本地文件路径及图片路径列表.
        """
        paths, images = [], []
        for att in message.attachments:
            safe_name = re.sub(r'[<>:"/\\|?*]', "_", os.path.basename(att.filename or f"file_{att.id}"))
            local_path = os.path.join(session.media_dir, f"{att.id}_{safe_name}")
            try:
                await att.save(local_path)
                paths.append(local_path)
                media_type = getattr(att, "content_type", "") or ""
                if media_type.startswith("image/") or os.path.splitext(local_path)[1].lower() in IMAGE_EXTS:
                    images.append(local_path)
                print(f"[Discord] saved attachment: {local_path}")
            except Exception as e:
                print(f"[Discord] failed to save attachment {att.filename}: {e}")
        return paths, images

    async def send_text(self, chat_id, content, **ctx):
        """发送文本消息到指定会话.

        自动按 split_limit 分段, 首次发送时解析并缓存 Discord 频道对象.

        Args:
            chat_id: 会话标识 ("dm:xxx" 或 "ch:xxx").
            content: 消息文本.
        """
        # 解析或从缓存获取 Discord channel 对象
        channel = self._channel_cache.get(chat_id)
        if channel is None:
            try:
                if chat_id.startswith("dm:"):
                    user = await self.client.fetch_user(int(chat_id[3:]))
                    channel = await user.create_dm()
                else:
                    channel = await self.client.fetch_channel(int(chat_id[3:]))
                self._channel_cache[chat_id] = channel
                if len(self._channel_cache) > 500:
                    self._channel_cache.popitem(last=False)  # LRU 淘汰
            except Exception as e:
                print(f"[Discord] cannot resolve channel for {chat_id}: {e}")
                return
        for part in split_text(content, self.split_limit):
            try:
                await channel.send(part)
            except Exception as e:
                print(f"[Discord] send error: {e}")

    async def send_done(self, chat_id, raw_text, *, session: ChannelSession, display_text=None,
                        files=None, **ctx):
        with output_files(raw_text, session, files) as attachments:
            body = display_text or _display_done_text(raw_text)
            if body and body != "...":
                await self.send_text(chat_id, body, **ctx)
            channel = self._channel_cache.get(chat_id)
            if channel:
                for path in attachments:
                    try:
                        upload = discord.File(path)
                        try:
                            await channel.send(file=upload)
                        finally:
                            upload.close()
                    except Exception as e:
                        print(f"[Discord] failed to send file {path}: {e}")
                        await self.send_text(chat_id, f"⚠️ 文件发送失败: {os.path.basename(path)}", **ctx)

    async def _handle_message(self, message):
        """处理收到的 Discord 消息.

        执行流程:
        1. 过滤自身/bot消息
        2. 权限检查
        3. Guild 频道: @mention 激活 / 已激活频道保持 / 未激活忽略
        4. 移除 @mention 文本, 下载附件
        5. 路由: 斜杠命令 → handle_command, 普通文本 → run_agent

        Args:
            message: discord.Message 实例.
        """
        if not channel_is_linked(self.source):
            return
        # 忽略自身和其他 bot 的消息
        if message.author == self.client.user or message.author.bot:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        is_guild = message.guild is not None
        conversation_id = getattr(message.channel, "id", None)
        if not conversation_id and not is_dm:
            return
        chat_id = self._chat_id(message)
        now = time.time()
        mentioned = bool(is_guild and self.client.user and self.client.user.mentioned_in(message))

        # 缓存 Discord channel 对象供 send_text 复用
        self._channel_cache[chat_id] = message.channel
        if len(self._channel_cache) > 500:
            self._channel_cache.popitem(last=False)

        user_id = str(message.author.id)
        user_name = str(message.author)

        # 访问控制
        if not public_access(ALLOWED) and user_id not in ALLOWED:
            print(f"[Discord] unauthorized user: {user_name} ({user_id})")
            return
        if not is_dm and not group_chats_allowed():
            print(f"[Discord] group chat disabled: {chat_id}")
            return

        # Guild 频道激活管理: @mention 激活, 已激活保持, 否则忽略
        if is_guild:
            active = self._is_active_channel(chat_id, now)
            if not mentioned and not active:
                return
            if mentioned or active:
                self._touch_active_channel(chat_id, now)

        # 移除 @mention 文本
        content = message.content or ""
        if is_guild and self.client.user:
            content = re.sub(rf"<@!?{self.client.user.id}>", "", content).strip()
        else:
            content = content.strip()

        session = self.router.bind(
            conversation_id or user_id, user_id, group=not is_dm, message_id=message.id,
        )

        # "退出频道" / "退出子区" 手动取消激活
        normalized = re.sub(r"\s+", "", content)
        if is_guild and normalized in EXIT_CHANNEL_TEXTS | EXIT_THREAD_TEXTS:
            self._deactivate_channel(chat_id)
            await asyncio.to_thread(session.command, "/stop")
            label = "子区" if normalized in EXIT_THREAD_TEXTS else "频道"
            await self.send_text(chat_id, f"✅ 已退出该{label}, 之后除非重新 @ 我, 否则不会主动响应。")
            print(f"[Discord] manually deactivated {chat_id} by {user_name} ({user_id})")
            return

        # 下载附件并追加到消息文本
        attachment_paths, image_paths = await self._download_attachments(message, session)
        if attachment_paths:
            paths_text = "\n".join(f"[附件: {p}]" for p in attachment_paths)
            content = f"{content}\n{paths_text}" if content else paths_text

        if not content:
            return

        print(f"[Discord] message from {user_name} ({user_id}, {'dm' if is_dm else 'guild'}): {content[:200]}")

        if content.startswith("/"):
            return await self.handle_command(chat_id, content, session=session, images=image_paths)

        # 后台执行 agent 任务
        task = asyncio.create_task(self.run_agent(chat_id, content, session=session, images=image_paths))
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def start(self):
        """启动 Discord Bot, 含自动重连.

        异常断开后递增退避重连 (5s → 300s max),
        稳定运行超过 60s 则重置退避计时器.
        """
        if not BOT_TOKEN or not ALLOWED:
            # Reject missing credentials before attempting to log in.
            self._setup_runtime(None)
        print("[Discord] bot starting...")
        delay, max_delay = 5, 300
        while True:
            started_at = time.monotonic()
            try:
                await self.client.start(BOT_TOKEN)
            except Exception as e:
                print(f"[Discord] error: {e}")
            if time.monotonic() - started_at >= 60:
                delay = 5
            print(f"[Discord] reconnect in {delay}s...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)


if __name__ == "__main__":
    _LOCK_SOCK = ensure_single_instance(19532, "Discord")
    redirect_log("dcapp.log", "Discord", ALLOWED)
    asyncio.run(DiscordApp().start())
