"""Bounded, per-conversation scheduling over the existing AgentRunner protocol."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from hashlib import sha256
import json
import logging
from pathlib import Path
from queue import Queue
import sqlite3
import threading
from typing import Callable
from uuid import uuid4

from zero_agent.core import checkpoint
from zero_agent.core.config import AgentConfig
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.extensions.builtin.channels.common import (
    clean_reply, snapshot_output_files, terminal_output_text,
)
from zero_agent.runners.agent_runner import AgentRunner
from zero_agent.runners.channel_agent import make_runner
from zero_agent.runners.channel_store import ChannelStore, Waiting

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Address:
    route: str
    session_id: str
    actor_id: str
    group: bool
    event: str | None
    request_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class Request:
    address: Address
    text: str
    images: list[str]
    capabilities: tuple[str, ...]
    on_turn: Callable | None
    exclude_outputs: tuple[str, ...] = ()
    reply: Waiting | None = None
    output: Queue = field(default_factory=Queue)
    cancel: threading.Event = field(default_factory=threading.Event)
    runner: AgentRunner | None = None


def failure(reason: str, *, cancelled: bool = False) -> dict:
    status = TerminalStatus.CANCELLED if cancelled else TerminalStatus.FAILED
    return TerminalEvent(status=status, reason=reason).to_dict()


def _checkpoint(directory: Path, sid: str) -> tuple[dict, str]:
    raw = checkpoint.checkpoint_path(directory / 'sessions', sid).read_bytes()
    data = json.loads(raw)
    if (data['session_id'] != sid or data['source'] != 'channel'
            or data['status'] != 'waiting' or not data['pending']['contract']['task_id']):
        raise ValueError('Invalid channel checkpoint')
    return data, sha256(raw).hexdigest()


class SessionRuntime:
    """The condition serializes admission, controls and commits, never model I/O.

    Only live requests need a Runner. Immutable snapshots allow releasing it
    immediately, including while waiting for a reply, without an idle worker pool.
    """

    def __init__(self, channel: str, root: Path, config: AgentConfig, *,
                 concurrency: int, max_pending: int, capacity: int,
                 allowed: Callable[[Address], bool]):
        if min(concurrency, max_pending, capacity) < 1:
            raise ValueError('Channel limits must be positive')
        self.channel = channel
        self.root = root
        self.config = config
        self.allowed = allowed
        self.store = ChannelStore(root)
        self.lock = threading.Condition()
        self._active: dict[str, Request] = {}
        self._pending: OrderedDict[str, deque[Request]] = OrderedDict()
        self._concurrency = concurrency
        self._max_pending = max_pending
        self._capacity = capacity
        self._closing = False
        self._storage_failed = False

    def busy(self, sid: str) -> bool:
        return sid in self._active or sid in self._pending

    def submit(self, req: Request, reply_id: str | None) -> Queue:
        address = req.address
        sid = address.session_id
        with self.lock:
            try:
                error = self._admit(req, reply_id)
            except sqlite3.Error:
                self._fail_pending()
                error = 'channel_storage_error'
            if error:
                req.output.put(failure(error))
            else:
                queue = self._pending.setdefault(sid, deque())
                if req.reply:
                    queue.appendleft(req)
                else:
                    queue.append(req)
                self._dispatch()
        return req.output

    def _admit(self, req: Request, reply_id: str | None) -> str | None:
        addr = req.address
        sid = addr.session_id
        if self._storage_failed:
            return 'channel_storage_error'
        if self._closing or self.store.current(addr.route) != sid:
            return 'stale_session'
        pending = self._pending.get(sid, ())
        waiting = self.store.waiting(sid)
        if reply_id is not None:
            active = self._active.get(sid)
            if (not waiting or waiting.wait_id != reply_id or waiting.actor != addr.actor_id
                    or (active and active.reply is not None)
                    or (pending and pending[0].reply is not None)):
                return 'invalid_reply'
            if len(self._active) >= self._concurrency and sum(map(len, self._pending.values())) >= self._capacity:
                return 'busy'
            req.reply = waiting
        elif waiting:
            return f'请先使用 /reply {waiting.wait_id} 答复或 /cancel 结束等待'
        elif len(pending) >= self._max_pending or sum(map(len, self._pending.values())) >= self._capacity:
            return 'busy'
        if not self.store.accept(sid, addr.request_id, addr.event):
            return 'duplicate'
        return None

    def _fail_pending(self) -> None:
        _log.exception('Channel storage failed')
        self._closing = self._storage_failed = True
        for queue in self._pending.values():
            for req in queue:
                req.output.put(failure('channel_storage_error'))
        self._pending.clear()

    def _dispatch(self) -> None:
        # One turn per ready key before rotating it to the tail. Paused keys
        # keep their FIFO backlog until the owner replies or cancels the wait.
        while not self._closing and len(self._active) < self._concurrency:
            try:
                sid = next((key for key, items in self._pending.items()
                            if key not in self._active and (items[0].reply or not self.store.waiting(key))), None)
                if sid is not None:
                    self.store.claim(self._pending[sid][0].address.request_id)
            except sqlite3.Error:
                self._fail_pending()
                return
            if sid is None:
                return
            queue = self._pending.pop(sid)
            req = queue.popleft()
            if queue:
                self._pending[sid] = queue
            self._active[sid] = req
            threading.Thread(target=self._run, args=(req,), name='za-channel', daemon=True).start()

    def stop(self, sid: str, actor: str, *, admin: bool, request_id: str | None = None) -> str:
        with self.lock:
            req = self._active.get(sid)
            if req and (not request_id or req.address.request_id == request_id):
                if not admin and req.address.actor_id != actor:
                    return '仅任务发起者或管理员可以停止。'
                req.cancel.set()
                if req.runner:
                    req.runner.abort()
                return '正在停止当前任务。'
            if request_id and self.withdraw(sid, actor, request_id):
                return '已撤回排队任务。'
            return '没有正在运行的任务。'

    def withdraw(self, sid: str, actor: str, request_id: str | None = None) -> int:
        with self.lock:
            queue = self._pending.get(sid)
            if not queue:
                return 0
            removed = 0
            for req in list(queue):
                addr = req.address
                if addr.actor_id == actor and (not request_id or addr.request_id == request_id):
                    self.store.finish(sid, addr.request_id, 'cancelled')
                    queue.remove(req)
                    req.output.put(failure('withdrawn', cancelled=True))
                    removed += 1
            if not queue:
                del self._pending[sid]
            return removed

    def cancel_wait(self, sid: str) -> None:
        with self.lock:
            active = self._active.get(sid)
            if active and active.reply and self.store.waiting(sid):
                active.cancel.set()
            queue = self._pending.get(sid)
            if queue and queue[0].reply:
                addr = queue[0].address
                self.withdraw(sid, addr.actor_id, addr.request_id)
            self.store.cancel_wait(sid)
            checkpoint.clear(self.root / sid / 'sessions', sid)
            self._dispatch()

    def _run(self, req: Request) -> None:
        addr = req.address
        sid = addr.session_id
        directory = self.root / sid
        history = waiting = None
        reply_consumed = False
        result = failure('channel_execution_error')

        def suppress_result(reason: str, *, cancelled: bool = False) -> None:
            nonlocal result
            if (files := result.get('files')) is not None:
                files.close()
            result = failure(reason, cancelled=cancelled)

        def consume_reply() -> TerminalEvent | None:
            nonlocal reply_consumed
            with self.lock:
                if req.cancel.is_set():
                    return TerminalEvent(status=TerminalStatus.CANCELLED, reason='user_cancelled')
                if not self.allowed(addr):
                    return TerminalEvent(status=TerminalStatus.FAILED, reason='access_revoked')
                try:
                    reply_consumed = self.store.consume_reply(sid, req.reply)
                except sqlite3.Error:
                    self._fail_pending()
                    return TerminalEvent(status=TerminalStatus.FAILED, reason='channel_storage_error')
            if not reply_consumed:
                return TerminalEvent(status=TerminalStatus.FAILED, reason='invalid_reply')
            return None

        def signal_activity() -> None:
            # A consumer only needs to know that work advanced. A pending
            # heartbeat already restarts its inactivity timeout.
            if req.output.empty():
                req.output.put({'type': 'activity'})

        try:
            if not self.allowed(addr):
                result = failure('access_revoked')
                return
            with self.lock:
                backend = self.store.backend(sid)
                snapshot = self.store.history(sid)
            runner = make_runner(self.config, directory, sid, group=addr.group)
            with self.lock:
                req.runner = runner
            runner.switch_backend(backend)
            if req.reply:
                data, digest = _checkpoint(directory, sid)
                if (digest != req.reply.digest or data['pending']['contract']['task_id'] != req.reply.task_id
                        or not runner.za.restore_checkpoint(data)):
                    raise ValueError('Mismatched continuation')
            elif snapshot:
                runner.replace_history(snapshot)
            if req.on_turn:
                runner.set_turn_end_hook(addr.request_id, req.on_turn)
            if not self.allowed(addr):
                result = failure('access_revoked')
                return
            result = runner.execute_task(
                req.text, None, source=self.channel, cancel_event=req.cancel, images=req.images,
                prompt_capabilities=req.capabilities,
                before_run=consume_reply if req.reply else None,
                on_activity=signal_activity if self.channel == 'wechat' else None,
            )
            if not self.allowed(addr):
                result = failure('access_revoked')
                return
            if result['status'] == 'waiting':
                data, digest = _checkpoint(directory, sid)
                task_id = data['pending']['contract']['task_id']
                waiting = Waiting(uuid4().hex, addr.actor_id, task_id, digest)
                result.update(wait_id=waiting.wait_id, task_id=task_id)
                payload = result.get('data') or {}
                question = payload.get('data') if isinstance(payload.get('data'), dict) else payload
                question['question'] = (question.get('question') or '请提供下一步输入。') + (
                    f'\n/reply {waiting.wait_id} <答复>')
                result['data'] = payload
            if result['status'] == 'completed':
                answer = terminal_output_text(result)
                if req.reply:
                    runner.replace_history(snapshot)
                    client = runner.za.client
                    client.prepare_for_new_task()
                    client.finish_task(data['pending']['contract']['user_request'], answer)
                history = json.dumps(checkpoint.normalize_history(runner.history), ensure_ascii=False)
                try:
                    files = snapshot_output_files(
                        clean_reply(answer) if self.channel == 'telegram' else answer,
                        directory / 'workspace', exclude=req.exclude_outputs,
                    )
                except OSError:
                    _log.exception('Channel attachment snapshot failed: %s', addr.request_id)
                    result['attachment_error'] = True
                else:
                    if files is not None:
                        result['files'] = files
        except Exception:
            _log.exception('Channel execution failed: %s', addr.request_id)
            result = failure('channel_execution_error')
            waiting = history = None
        finally:
            with self.lock:
                runner, req.runner = req.runner, None
            try:
                if runner:
                    try:
                        runner.za.close_response_log()
                    finally:
                        runner.za.close()
            finally:
                with self.lock:
                    # A stop and terminal publication are serialized here. File
                    # copying and runner cleanup can take place after permission
                    # was last checked.
                    if req.cancel.is_set():
                        suppress_result('user_cancelled', cancelled=True)
                        waiting = history = None
                    elif not self.allowed(addr):
                        suppress_result('access_revoked')
                        waiting = history = None
                    try:
                        self.store.finish(sid, addr.request_id, result['status'], history=history, waiting=waiting)
                    except Exception:
                        suppress_result('channel_storage_error')
                        waiting = None
                        self._fail_pending()
                    if not waiting and (not req.reply or reply_consumed):
                        checkpoint.clear(directory / 'sessions', sid)
                    del self._active[sid]
                    if result['status'] in ('completed', 'waiting') and not self.allowed(addr):
                        suppress_result('access_revoked')
                    req.output.put(result)
                    self.lock.notify_all()
                    self._dispatch()

    def close(self) -> None:
        with self.lock:
            self._closing = True
            for sid, queue in list(self._pending.items()):
                for req in list(queue):
                    self.withdraw(sid, req.address.actor_id)
            for sid in list(self._active):
                self.stop(sid, '', admin=True)
            if not self.lock.wait_for(lambda: not self._active, timeout=5):
                _log.error('Channel shutdown pending: %d workers', len(self._active))
                return
            self.store.close()
