"""Channel routing. A binding belongs to one inbound event, never to a bot singleton."""
from __future__ import annotations

import atexit
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
import threading
from typing import Callable

from zero_agent.core.config import AgentConfig, ConfigError, load_default_config
from zero_agent.extensions.builtin.channels import config as channel_config
from zero_agent.extensions.builtin.channels.common import (
    HELP_TEXT, group_chats_allowed, public_access, to_allowed_set,
)
from zero_agent.extensions.builtin.channels.shared import review_cmd
from zero_agent.runners.channel_agent import make_runner, workspace_attachment
from zero_agent.runners.session_runtime import Address, Request, SessionRuntime, failure


def _key(*fields) -> str:
    return json.dumps(fields, separators=(',', ':'), ensure_ascii=False)


def _id(value) -> str:
    return '' if value is None else str(value).strip()


class SessionRouter:
    """One lazy router per channel account. Creating one never starts a model."""

    def __init__(self, channel: str, account_id=None, *, root: Path | None = None,
                 config: AgentConfig | None = None, admins: set[str] | None = None,
                 concurrency: int = 2, max_pending: int = 8, capacity: int = 64):
        self.channel = channel
        prefix = f'ZA_{channel.upper()}'
        self.account_id = os.environ.get(f'{prefix}_ACCOUNT_ID', '').strip() or _id(account_id)
        self.admins = admins if admins is not None else set(
            filter(None, map(str.strip, os.environ.get(f'{prefix}_ADMINS', '').split(',')))
        )
        self._root = root
        self._config = config
        self._limits = dict(concurrency=concurrency, max_pending=max_pending, capacity=capacity)
        self._runtime: SessionRuntime | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._side_questions = threading.BoundedSemaphore(1)

    @property
    def config(self) -> AgentConfig:
        if self._config is None:
            self._config = load_default_config()
        return self._config

    @property
    def llmclient(self):
        # ZeroAgent creates every configured backend before running any request.
        try:
            config = self.config
            config.validate()
        except ConfigError:
            return None
        if all(backend.api_key and backend.model for backend in config.llm_backends.values()):
            return config.llm_backends[config.default_backend]
        return None

    def list_llms(self, active: str | None = None) -> list[tuple[int, str, bool]]:
        return [(i, f'{name}/{item.model}', name == (active or self.config.default_backend))
                for i, (name, item) in enumerate(self.config.llm_backends.items())]

    def _allowed(self, address: Address) -> bool:
        prefix = {'telegram': 'tg', 'feishu': 'fs'}.get(self.channel, self.channel)
        try:
            users = to_allowed_set(channel_config.load_keys().get(f'{prefix}_allowed_users'))
        except channel_config.ChannelConfigError:
            return False
        return ((public_access(users) or address.actor_id in users)
                and (not address.group or group_chats_allowed()))

    def _open(self) -> SessionRuntime:
        with self._lock:
            if self._closed:
                raise RuntimeError('Channel router closed')
            if not self.account_id:
                raise ValueError(f'Missing bot identity: set ZA_{self.channel.upper()}_ACCOUNT_ID')
            if self._runtime is None:
                root = self._root or Path(self.config.sessions_dir).expanduser().resolve() / 'channels'
                partition = sha256(_key(self.channel, self.account_id).encode()).hexdigest()
                self._runtime = SessionRuntime(self.channel, Path(root).resolve() / partition, self.config,
                                               allowed=self._allowed, **self._limits)
                atexit.register(self.close)
            return self._runtime

    def bind(self, chat_id, actor_id, *, group=False, topic='', message_id='') -> ChannelSession:
        actor, chat = _id(actor_id), _id(chat_id)
        if not actor or not chat:
            raise ValueError('Channel events require a conversation and an actor')
        runtime = self._open()
        route = _key(self.channel, self.account_id, 'group' if group else 'dm', chat, _id(topic))
        event = _key(route, _id(message_id)) if _id(message_id) else None
        with runtime.lock:
            sid = runtime.store.current(route) or runtime.store.create(route, self.config.default_backend)
        return ChannelSession(self, runtime, Address(route, sid, actor, group, event))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            atexit.unregister(self.close)
        if self._runtime:
            self._runtime.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class ChannelSession:
    def __init__(self, router: SessionRouter, runtime: SessionRuntime, address: Address):
        self._router = router
        self._runtime = runtime
        self._address = address
        self.actor_id = address.actor_id
        self.session_id = address.session_id
        self.request_id = address.request_id
        self._directory = runtime.root / self.session_id
        self.workspace_dir = str(self._directory / 'workspace')

    @property
    def media_dir(self) -> str:
        directory = Path(self.workspace_dir) / 'media' / self._address.request_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return str(directory)

    @property
    def is_running(self) -> bool:
        with self._runtime.lock:
            return self._runtime.busy(self.session_id)

    def list_llms(self):
        with self._runtime.lock:
            return self._router.list_llms(self._runtime.store.backend(self.session_id))

    @property
    def llm_no(self) -> int:
        return next((i for i, _, active in self.list_llms() if active), -1)

    def get_llm_name(self) -> str:
        return next((name for _, name, active in self.list_llms() if active), '未配置')

    def abort(self) -> str:
        """A provider timeout belongs to this event, not to a newer turn."""
        return self._runtime.stop(self.session_id, self.actor_id, admin=False,
                                  request_id=self.request_id)

    def put_task(self, text, source=None, images=None, prompt_capabilities=(), *,
                 on_turn=None, exclude_outputs=()) -> Queue:
        def reject(reason):
            out = Queue()
            out.put(failure(reason))
            return out

        if not self._runtime.allowed(self._address):
            return reject('access_revoked')
        paths = []
        try:
            for item in images or ():
                paths.append(str(workspace_attachment(Path(self.workspace_dir), item)))
        except (OSError, ValueError, TypeError):
            return reject('invalid_attachment')
        reply_id = None
        parts = text.split(maxsplit=2)
        op = parts[0].lower() if parts else ''
        if op == '/reply':
            if len(parts) != 3:
                return reject('用法: /reply <wait_id> <答复>')
            reply_id, text = parts[1:]
        elif op == '/review':
            output = Queue()
            text = review_cmd.prepare_channel(
                text.strip()[len(op):].strip(), output, language=self._router.config.resolved_language,
            )
            if text is None:
                return output
        req = Request(self._address, text, paths, tuple(prompt_capabilities), on_turn,
                      exclude_outputs=tuple(exclude_outputs))
        return self._runtime.submit(req, reply_id)

    def command(self, cmd: str) -> str:
        prepared = self.prepare_command(cmd)
        return prepared() if callable(prepared) else prepared

    def prepare_command(self, cmd: str) -> str | Callable[[], str]:
        """Handle controls in receive order and defer only side question I/O."""
        parts = cmd.strip().split(maxsplit=1)
        if not parts:
            return HELP_TEXT
        op, arg = parts[0].lower(), parts[1].strip() if len(parts) > 1 else ''
        runtime, addr = self._runtime, self._address
        if not runtime.allowed(addr):
            return '当前用户无权执行该命令。'
        with runtime.lock:
            store = runtime.store
            if store.current(addr.route) != self.session_id:
                return '会话已切换，请重新发送命令。'
            if addr.event and not store.accept(self.session_id, addr.request_id, addr.event, 'command'):
                return '该命令已处理。'
            if op != '/btw':
                return self._control(op, arg)
            if not arg:
                return '用法: /btw <问题>'
            history = store.history(self.session_id)
            backend = store.backend(self.session_id)
            if not self._router._side_questions.acquire(blocking=False):
                return '当前已有侧问正在运行。'

        def answer() -> str:
            try:
                side = make_runner(runtime.config, self._directory, self.session_id, group=addr.group)
                try:
                    side.switch_backend(backend)
                    side.replace_history(history)
                    return str(side.llmclient.backend.ask(arg))
                finally:
                    try:
                        side.za.close_response_log()
                    finally:
                        side.za.close()
            finally:
                self._router._side_questions.release()

        return answer

    def _control(self, op: str, arg: str) -> str:
        runtime, addr, sid = self._runtime, self._address, self.session_id
        store = runtime.store
        admin = self.actor_id in self._router.admins
        wait = store.waiting(sid)
        if op in ('/stop', '/abort'):
            return runtime.stop(sid, self.actor_id, admin=admin)
        if op == '/status':
            status = '运行中' if self.is_running else '空闲'
            if wait:
                status = f'等待答复：/reply {wait.wait_id} <答复>'
            if store.interrupted(sid):
                status += '；此前任务中断，未自动重试，请核对结果。'
            return f'状态: {status}\nLLM: [{self.llm_no}] {self.get_llm_name()}'
        if op == '/cancel':
            if wait and (wait.actor == self.actor_id or admin):
                runtime.cancel_wait(sid)
                return '已取消等待。'
            return f'已撤回本人排队任务：{runtime.withdraw(sid, self.actor_id)}'
        if op == '/llm' and not arg:
            return '\n'.join(f'{"→" if active else "  "} [{i}] {name}'
                             for i, name, active in self.list_llms())
        if op not in ('/new', '/restore', '/continue', '/llm'):
            return HELP_TEXT
        if addr.group and not admin:
            return '仅群管理员可操作。'
        if op == '/continue' and not arg:
            return '\n'.join(f'/continue {old}' for old in store.archives(addr.route)) or '没有历史会话。'
        if wait or self.is_running:
            return '请先完成当前任务或取消等待。'
        if op == '/llm':
            names = list(runtime.config.llm_backends)
            if not arg.isdecimal() or len(arg) > 6 or int(arg) >= len(names):
                return f'用法: /llm <0-{len(names) - 1}>'
            store.set_backend(sid, names[int(arg)])
            return f'已切换到 [{self.llm_no}] {self.get_llm_name()}'
        if op == '/new':
            store.create(addr.route, runtime.config.default_backend)
            return '已开启新对话。'
        archives = store.archives(addr.route)
        target = arg or (archives[0] if archives else None)
        if target not in archives:
            return '没有可恢复的历史会话。'
        store.create(addr.route, runtime.config.default_backend, restore=target)
        return '已恢复历史对话。'
