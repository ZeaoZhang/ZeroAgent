"""Telegram Bot 前端 for ZeroAgent.

使用 python-telegram-bot 库。每次更新绑定到对应的渠道会话。

Usage:
    python -m zero_agent.extensions.builtin.channels.providers.telegram_app
"""

from __future__ import annotations

import asyncio
import os
import queue as Q
import re
import sys
import time
import random
import uuid

# —— Agent setup ——
from zero_agent.extensions.builtin.channels.common import (
    channel_is_linked,
    PROMPT_CAPABILITY_FILE_DELIVERY,
    HELP_TEXT,
    TELEGRAM_MENU_COMMANDS,
    clean_reply,
    ensure_single_instance,
    output_files,
    group_chats_allowed,
    load_keys,
    public_access,
    redirect_log,
    require_runtime,
    split_text,
    extract_waiting_event,
    terminal_reply_text,
    terminal_output_text,
    terminal_attachment_notice,
    terminal_notice,
)
from zero_agent.extensions.builtin.channels.shared.session_router import ChannelSession, SessionRouter

_KEYS = load_keys()


def _bot_id(token):
    prefix, sep, _ = str(token or "").partition(":")
    return prefix if sep and prefix.isascii() and prefix.isdigit() else None


router = SessionRouter("telegram", _bot_id(_KEYS.get("tg_bot_token")))

# Normalize to strings: config/env give IDs as strings while Telegram events
# carry ints, so a raw set comparison silently rejects the owner.
ALLOWED = {str(item).strip() for item in _KEYS.get("tg_allowed_users", []) if str(item).strip()}


def _unauthorized(uid) -> bool:
    """Only an explicit '*' is public; every other allow list is exact-match."""
    return uid is None or (not public_access(ALLOWED) and str(uid) not in ALLOWED)


async def _bind_update(update, query=None) -> ChannelSession | None:
    """Authorize before opening the conversation, including on button presses."""
    if not channel_is_linked("telegram"):
        return None
    uid = getattr(update.effective_user, "id", None)
    message = query.message if query is not None else update.message
    # Telegram represents messages sent on behalf of a chat with a shared
    # identity. Only a personal sender can own a request or accept a reply.
    if (_unauthorized(uid) or getattr(update.effective_user, "is_bot", False)
            or (query is None and getattr(message, "sender_chat", None) is not None)):
        if query is not None:
            await query.answer("no", show_alert=True)
        elif message is not None:
            await message.reply_text("no")
        return None
    chat = update.effective_chat or getattr(message, "chat", None)
    group = getattr(chat, "type", "private") != "private"
    chat_id = getattr(chat, "id", None)
    if message is None or (group and (not chat_id or not group_chats_allowed())):
        if query is not None:
            await query.answer("no", show_alert=True)
        return None
    message_id = getattr(message, "message_id", "")
    # Telegram also marks ordinary group replies with a thread ID. Only a
    # forum topic is a separate conversation.
    topic = getattr(message, "message_thread_id", None) if getattr(message, "is_topic_message", True) else None
    if query is not None:
        # A menu can have several clicks on the same Telegram message.
        message_id = f"callback:{query.id}"
    return router.bind(
        chat_id or uid, uid, group=group,
        topic=topic or "",
        message_id=message_id,
    )


# —— Telegram SDK ——
try:
    from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.constants import ChatType, MessageLimit, ParseMode
    from telegram.error import RetryAfter
    from telegram.ext import (
        ApplicationBuilder,
        CallbackQueryHandler,
        MessageHandler,
        filters,
        ContextTypes,
    )
    from telegram.helpers import escape_markdown
    from telegram.request import HTTPXRequest
except ImportError:
    print("Please install python-telegram-bot: pip install python-telegram-bot")
    sys.exit(1)

# —— 常量 ——
_DRAFT_HINT = "thinking..."
_STREAM_SUFFIX = " ⏳"
_STREAM_SEGMENT_LIMIT = max(1200, MessageLimit.MAX_TEXT_LENGTH - 256)
_STREAM_UPDATE_INTERVAL_SECONDS = 2.0
_STREAM_MIN_UPDATE_CHARS = 400
_RETRY_AFTER_MARGIN_SECONDS = 1.0
_QUEUE_WAIT_SECONDS = 1
_ASK_CALLBACK_PREFIX = "ask:"
_LLM_CALLBACK_PREFIX = "llm:"
_ASK_CANCEL_ACTION = "none"
_ASK_MULTI_DONE_ACTION = "done"
_ASK_TOGGLE_ACTION = "toggle"
_ASK_CANCEL_LABEL = "none of these above"
_ASK_CANCEL_PROMPT = "已取消选择, 请直接回复 /reply {wait_id} <回答> 或使用 /cancel。"
_ASK_MULTI_HINT = "可多选: 点选项目后点击 Done 提交。"
_ASK_MULTI_EMPTY_HINT = "请至少选择一项, 或选择 none of these above。"
_LLM_MENU_PROMPT = "请选择要切换的 LLM:"
_ask_menu_store = {}
_llm_menu_store = {}
_MULTI_SELECT_RE = re.compile(r"\[?(?:多选|multi(?:[-_ ]?select)?|select all)\]?", re.IGNORECASE)
_QUOTE_OPEN_TAG = "<_quote_>"
_QUOTE_CLOSE_TAG = "</_quote_>"
_QUOTE_TOKEN_PATTERN = re.escape(_QUOTE_OPEN_TAG) + r"([\s\S]*?)" + re.escape(_QUOTE_CLOSE_TAG)
_MD_TOKEN_RE = re.compile(
    (
        r"(`{3,})([A-Za-z0-9_+-]*)\n([\s\S]*?)\1"
        r"|" + _QUOTE_TOKEN_PATTERN
        + r"|\[([^\]]+)\]\(([^)\n]+)\)"
        r"|`([^`\n]+)`"
        r"|\*\*([^\n]+?)\*\*"
        r"|__([^\n]+?)__"
        r"|~~([^\n]+?)~~"
        r"|(?<!\*)\*(?!\*)([^\n]+?)(?<!\*)\*(?!\*)"
    ),
    re.DOTALL,
)


# —— Markdown 工具 ——

def _make_draft_id():
    return random.randint(1, 2**31 - 1)


def _visible_segments(text):
    text = (text or "").strip()
    if not text:
        return []
    segments = []
    for part in split_text(text, _STREAM_SEGMENT_LIMIT):
        segments.extend(_markdown_safe_segments(part))
    return segments


def _markdown_safe_segments(text, limit=None):
    limit = limit or MessageLimit.MAX_TEXT_LENGTH
    text = (text or "").strip()
    if not text:
        return []
    if len(_to_markdown_v2(text)) <= limit:
        return [text]
    parts = []
    remaining = text
    while remaining:
        if len(_to_markdown_v2(remaining)) <= limit:
            parts.append(remaining)
            break
        low, high, best = 1, len(remaining), 1
        while low <= high:
            mid = (low + high) // 2
            if len(_to_markdown_v2(remaining[:mid].rstrip() or remaining[:mid])) <= limit:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        cut = remaining.rfind("\n", 0, best)
        if cut < max(1, best * 0.6):
            cut = best
        chunk = remaining[:cut].rstrip() or remaining[:best]
        parts.append(chunk)
        remaining = remaining[len(chunk):].lstrip()
    return parts


def _render_file_markers(text):
    def repl(match):
        return os.path.basename(match.group(1))
    return re.sub(r"\[FILE:([^\]]+)\]", repl, text or "").strip()


async def _send_files(root_msg, files):
    failed = []
    for fpath in files:
        if fpath.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
            try:
                with open(fpath, "rb") as fp:
                    await root_msg.reply_photo(fp)
            except Exception as exc:
                print(f"[Telegram] failed to send image {fpath}: {exc}", flush=True)
                failed.append(os.path.basename(fpath))
        else:
            try:
                with open(fpath, "rb") as fp:
                    await root_msg.reply_document(fp)
            except Exception as exc:
                print(f"[Telegram] failed to send file {fpath}: {exc}", flush=True)
                failed.append(os.path.basename(fpath))
    if failed:
        try:
            await root_msg.reply_text("⚠️ 文件发送失败: " + "、".join(failed))
        except Exception as exc:
            print(f"[Telegram] failed to report file delivery errors: {exc}", flush=True)


def _escape_pre(text):
    return escape_markdown(text or "", version=2, entity_type="pre")


def _escape_code(text):
    return escape_markdown(text or "", version=2, entity_type="code")


def _escape_link_target(text):
    return escape_markdown(text or "", version=2, entity_type="text_link")


def _quote_to_markdown_v2(text):
    lines = (text or "").strip().splitlines() or [""]
    return "\n".join(f"> {escape_markdown(line, version=2)}" for line in lines)


def _to_markdown_v2(text):
    if not text:
        return ""
    parts, pos = [], 0
    for match in _MD_TOKEN_RE.finditer(text):
        parts.append(escape_markdown(text[pos:match.start()], version=2))
        if match.group(1):
            lang = re.sub(r"[^A-Za-z0-9_+-]", "", match.group(2) or "")
            code = _escape_pre(match.group(3) or "")
            header = f"```{lang}\n" if lang else "```\n"
            parts.append(f"{header}{code}\n```")
        elif match.group(4) is not None:
            parts.append(_quote_to_markdown_v2(match.group(4)))
        elif match.group(5) is not None:
            label = escape_markdown(match.group(5), version=2)
            target = _escape_link_target(match.group(6))
            parts.append(f"[{label}]({target})")
        elif match.group(7) is not None:
            parts.append(f"`{_escape_code(match.group(7))}`")
        elif match.group(8) is not None:
            parts.append(f"*{escape_markdown(match.group(8), version=2)}*")
        elif match.group(9) is not None:
            parts.append(f"*{escape_markdown(match.group(9), version=2)}*")
        elif match.group(10) is not None:
            parts.append(f"~{escape_markdown(match.group(10), version=2)}~")
        elif match.group(11) is not None:
            parts.append(f"_{escape_markdown(match.group(11), version=2)}_")
        pos = match.end()
    parts.append(escape_markdown(text[pos:], version=2))
    return "".join(parts)


def _is_not_modified_error(exc):
    return "not modified" in str(exc).lower()


# —— ask_user 菜单 ——

def _extract_ask_user_event(item):
    event = extract_waiting_event(item)
    if not event or not event["candidates"] or not item.get("wait_id"):
        return None
    return {
        "wait_id": item["wait_id"],
        "question": event["question"],
        "candidates": event["candidates"],
        "multi": bool(_MULTI_SELECT_RE.search(event["question"])),
    }


def _build_ask_user_markup(menu_id, candidates, multi=False, selected_indexes=None):
    selected_indexes = set(selected_indexes or [])
    rows = []
    for idx, candidate in enumerate(candidates):
        if multi:
            label = f"✓ {candidate}" if idx in selected_indexes else candidate
            action = f"{_ASK_TOGGLE_ACTION}:{idx}"
        else:
            label = candidate
            action = str(idx)
        rows.append([
            InlineKeyboardButton(label, callback_data=f"{_ASK_CALLBACK_PREFIX}{menu_id}:{action}")
        ])
    if multi:
        rows.append([
            InlineKeyboardButton("Done", callback_data=f"{_ASK_CALLBACK_PREFIX}{menu_id}:{_ASK_MULTI_DONE_ACTION}")
        ])
    rows.append([
        InlineKeyboardButton(_ASK_CANCEL_LABEL, callback_data=f"{_ASK_CALLBACK_PREFIX}{menu_id}:{_ASK_CANCEL_ACTION}")
    ])
    return InlineKeyboardMarkup(rows)


def _build_llm_markup(menu_id, llms):
    rows = []
    for idx, name, current in llms:
        label = f"→ [{idx}] {name}" if current else f"[{idx}] {name}"
        rows.append([
            InlineKeyboardButton(label, callback_data=f"{_LLM_CALLBACK_PREFIX}{menu_id}:{idx}")
        ])
    return InlineKeyboardMarkup(rows)


def _parse_menu_callback_data(data, prefix):
    if not (data or "").startswith(prefix):
        return None, None
    payload = data[len(prefix):]
    menu_id, sep, action = payload.partition(":")
    if not sep or not menu_id or not action:
        return None, None
    return menu_id, action


def _menu_owner(session: ChannelSession):
    # One current keyboard of each kind per actor and session. A newer
    # question supersedes the previous keyboard even in the same session.
    return session.session_id, session.actor_id


async def _bound_menu(update, store, prefix):
    query = update.callback_query
    if query is None:
        return None
    session = await _bind_update(update, query)
    if session is None:
        return None
    menu_id, action = _parse_menu_callback_data(query.data, prefix)
    if not menu_id:
        await query.answer("菜单无效")
        return None
    menu = store.get(_menu_owner(session))
    if not menu or menu["menu_id"] != menu_id:
        # A different member may have clicked the owner's keyboard. Do not
        # remove or edit it on a mismatch.
        await query.answer("菜单已过期")
        return None
    return session, menu_id, menu, action


def _render_ask_user_result(event, selected=None, cancelled=False):
    question = str(event.get("question") or "请选择下一步操作：").strip() or "请选择下一步操作："
    candidates = event.get("candidates") or []
    lines = [question, "", "选项："]
    for idx, candidate in enumerate(candidates, start=1):
        lines.append(f"{idx}. {candidate}")
    lines.append(f"{len(candidates) + 1}. {_ASK_CANCEL_LABEL}")
    lines.append("")
    if cancelled:
        lines.append(f"已取消：{_ASK_CANCEL_LABEL}")
    elif selected:
        lines.append(f"已选择：{selected}")
    text = "\n".join(lines)
    if len(text) > MessageLimit.MAX_TEXT_LENGTH:
        text = text[:MessageLimit.MAX_TEXT_LENGTH - 18].rstrip() + "\n...[truncated]"
    return text


async def _clear_ask_reply_markup(query):
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as exc:
        print(f"[TG ask_user menu cleanup] {type(exc).__name__}: {exc}", flush=True)


async def _edit_ask_user_result(query, event, selected=None, cancelled=False):
    try:
        await query.edit_message_text(
            _render_ask_user_result(event, selected=selected, cancelled=cancelled),
            reply_markup=None,
        )
    except Exception as exc:
        print(f"[TG ask_user menu edit] {type(exc).__name__}: {exc}", flush=True)
        await _clear_ask_reply_markup(query)


async def _send_ask_user_menu(root_msg, event, session):
    menu_id = uuid.uuid4().hex[:16]
    candidates = event["candidates"]
    multi = bool(event.get("multi"))
    owner = _menu_owner(session)
    _ask_menu_store[owner] = {
        **event,
        "menu_id": menu_id,
        "selected": [],
    }
    prompt = event["question"]
    if multi:
        prompt += f"\n\n{_ASK_MULTI_HINT}"
    prompt += f"\n请回复: /reply {event['wait_id']} <回答>"
    try:
        await root_msg.reply_text(
            prompt,
            reply_markup=_build_ask_user_markup(menu_id, candidates, multi=multi),
        )
    except Exception as exc:
        if _ask_menu_store.get(owner, {}).get("menu_id") == menu_id:
            _ask_menu_store.pop(owner)
        print(f"[TG ask_user menu error] {type(exc).__name__}: {exc}", flush=True)
        fallback = prompt + "\n" + "\n".join(f"- {c}" for c in candidates)
        await root_msg.reply_text(fallback)


# —— Telegram 流式会话 ——

class _TelegramStreamSession:
    def __init__(self, root_msg):
        self.root_msg = root_msg
        self.private_chat = getattr(getattr(root_msg, "chat", None), "type", "") == ChatType.PRIVATE
        self.can_use_draft = self.private_chat
        self.draft_id = _make_draft_id()
        self.live_msg = None
        self.raw_text = ""
        self.sent_segments = 0
        self.active_display = ""
        self.pending_display = ""
        self._edit_overflow_msgs = {}
        self.retry_until = 0.0
        self.last_update_at = 0.0
        self.last_update_raw_len = 0

    def _now(self):
        return time.monotonic()

    def _retry_after_seconds(self, exc):
        retry_after = getattr(exc, "_retry_after", None)
        if retry_after is None:
            retry_after = getattr(exc, "retry_after", 0) or 0
        if hasattr(retry_after, "total_seconds"):
            retry_after = retry_after.total_seconds()
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            return 0.0

    def _set_retry_after(self, exc):
        wait_seconds = self._retry_after_seconds(exc) + _RETRY_AFTER_MARGIN_SECONDS
        self.retry_until = max(self.retry_until, self._now() + wait_seconds)

    def _is_retrying(self):
        return self._now() < self.retry_until

    async def _wait_for_retry(self):
        remaining = self.retry_until - self._now()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _should_stream_update(self, display):
        if display == self.active_display:
            return False
        if self.last_update_at <= 0:
            return True
        elapsed = self._now() - self.last_update_at
        raw_delta = len(self.raw_text) - self.last_update_raw_len
        return elapsed >= _STREAM_UPDATE_INTERVAL_SECONDS or raw_delta >= _STREAM_MIN_UPDATE_CHARS

    def _mark_stream_update(self, display):
        self.active_display = display
        self.pending_display = ""
        self.last_update_at = self._now()
        self.last_update_raw_len = len(self.raw_text)

    def _stream_display(self, text):
        base = (text or _DRAFT_HINT).strip() or _DRAFT_HINT
        safe_parts = _markdown_safe_segments(base)
        base = safe_parts[-1] if safe_parts else _DRAFT_HINT
        if base == _DRAFT_HINT:
            return base
        display = base + _STREAM_SUFFIX
        if len(_to_markdown_v2(display)) <= MessageLimit.MAX_TEXT_LENGTH:
            return display
        return base

    async def prime(self):
        if self.can_use_draft:
            draft_result = await self._send_draft(_DRAFT_HINT)
            if draft_result is True:
                self.active_display = _DRAFT_HINT
                return
            if draft_result is None:
                self.active_display = _DRAFT_HINT
                return
        try:
            await self._upsert_live_message(_DRAFT_HINT, wait_retry=False)
        except RetryAfter:
            self.active_display = _DRAFT_HINT
            return
        self.active_display = _DRAFT_HINT

    async def add_chunk(self, chunk):
        if not chunk:
            return
        self.raw_text += chunk
        await self._refresh(done=False)

    async def finalize(self, full_text=None, files=()):
        if full_text is not None:
            self.raw_text = full_text
        await self._refresh(done=True, files=files)

    async def finish_with_notice(self, notice):
        if self.raw_text.strip():
            await self.finalize()
            await self._reply_text(notice)
            return
        if self.live_msg is not None:
            await self._edit_text(self.live_msg, notice)
            self.live_msg = None
            self.active_display = ""
            return
        await self._reply_text(notice)
        self.active_display = ""

    async def _refresh(self, done, files=()):
        cleaned = clean_reply(self.raw_text) if self.raw_text.strip() else ""
        body = _render_file_markers(cleaned)
        if done and not body and files:
            body = "已生成附件"
        segments = _visible_segments(body)
        finalized_target = len(segments) if done else max(len(segments) - 1, 0)
        while self.sent_segments < finalized_target:
            await self._finalize_segment(segments[self.sent_segments])
            self.sent_segments += 1
        if done:
            if files:
                await _send_files(self.root_msg, files)
            return
        active_text = segments[-1] if segments else _DRAFT_HINT
        await self._stream_active(active_text)

    async def _stream_active(self, text):
        display = self._stream_display(text)
        if display == self.active_display:
            return
        self.pending_display = display
        if self._is_retrying() or not self._should_stream_update(display):
            return
        try:
            if self.can_use_draft:
                draft_result = await self._send_draft(display)
                if draft_result is True:
                    self._mark_stream_update(display)
                    return
                if draft_result is None:
                    return
            await self._upsert_live_message(display, wait_retry=False)
            self._mark_stream_update(display)
        except RetryAfter:
            return

    async def _finalize_segment(self, text):
        final_text = (text or "").strip() or "..."
        if self.live_msg is not None:
            await self._edit_text(self.live_msg, final_text)
            self.live_msg = None
        else:
            await self._reply_text(final_text)
        self.active_display = ""
        if self.can_use_draft:
            self.draft_id = _make_draft_id()


    async def _send_draft(self, text):
        try:
            await self.root_msg.reply_text_draft(
                self.draft_id,
                _to_markdown_v2(text),
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return True
        except RetryAfter as exc:
            self._set_retry_after(exc)
            return None
        except Exception as exc:
            if _is_not_modified_error(exc):
                return True
            print(f"[TG draft fallback] {type(exc).__name__}: {exc}", flush=True)
            self.can_use_draft = False
            self.draft_id = _make_draft_id()
            return False

    async def _retry_call(self, func, *args):
        while True:
            await self._wait_for_retry()
            try:
                return await func(*args)
            except RetryAfter as exc:
                self._set_retry_after(exc)

    async def _reply_text_once(self, text):
        markdown = _to_markdown_v2(text)
        try:
            return await self.root_msg.reply_text(markdown, parse_mode=ParseMode.MARKDOWN_V2)
        except RetryAfter as exc:
            self._set_retry_after(exc)
            raise
        except Exception as exc:
            if _is_not_modified_error(exc):
                return None
            try:
                return await self.root_msg.reply_text(text)
            except RetryAfter as retry_exc:
                self._set_retry_after(retry_exc)
                raise

    async def _reply_text(self, text, wait_retry=True):
        last_msg = None
        for segment in _markdown_safe_segments(text) or ["..."]:
            if wait_retry:
                last_msg = await self._retry_call(self._reply_text_once, segment)
            else:
                last_msg = await self._reply_text_once(segment)
        return last_msg

    async def _edit_text_once(self, msg, text):
        markdown = _to_markdown_v2(text)
        try:
            updated = await msg.edit_text(markdown, parse_mode=ParseMode.MARKDOWN_V2)
        except RetryAfter as exc:
            self._set_retry_after(exc)
            raise
        except Exception as exc:
            if _is_not_modified_error(exc):
                return msg
            try:
                updated = await msg.edit_text(text)
            except RetryAfter as retry_exc:
                self._set_retry_after(retry_exc)
                raise
        return updated if hasattr(updated, "edit_text") else msg

    def _message_key(self, msg):
        chat_id = getattr(getattr(msg, "chat", None), "id", None)
        message_id = getattr(msg, "message_id", None)
        if chat_id is not None and message_id is not None:
            return (chat_id, message_id)
        if message_id is not None:
            return ("message", message_id)
        return ("object", id(msg))

    async def _delete_text_once(self, msg):
        delete = getattr(msg, "delete", None)
        if delete is None:
            return
        try:
            result = delete()
            if hasattr(result, "__await__"):
                await result
        except RetryAfter as exc:
            self._set_retry_after(exc)
            raise
        except Exception as exc:
            print(f"[TG stale overflow delete error] {type(exc).__name__}: {exc}", flush=True)

    async def _delete_text(self, msg, wait_retry=True):
        if wait_retry:
            await self._retry_call(self._delete_text_once, msg)
        else:
            await self._delete_text_once(msg)

    async def _edit_text(self, msg, text, wait_retry=True):
        segments = _markdown_safe_segments(text) or ["..."]
        old_key = self._message_key(msg)
        overflow_msgs = self._edit_overflow_msgs.get(old_key, [])
        if wait_retry:
            updated = await self._retry_call(self._edit_text_once, msg, segments[0])
        else:
            updated = await self._edit_text_once(msg, segments[0])
        primary_msg = updated if hasattr(updated, "edit_text") else msg
        self._edit_overflow_msgs.pop(old_key, None)

        new_overflow_msgs = []
        for index, segment in enumerate(segments[1:]):
            if index < len(overflow_msgs):
                overflow_msg = overflow_msgs[index]
                if wait_retry:
                    edited_overflow = await self._retry_call(self._edit_text_once, overflow_msg, segment)
                else:
                    edited_overflow = await self._edit_text_once(overflow_msg, segment)
                new_overflow_msgs.append(
                    edited_overflow if hasattr(edited_overflow, "edit_text") else overflow_msg
                )
            else:
                new_overflow_msgs.append(await self._reply_text(segment, wait_retry=wait_retry))

        for stale_msg in overflow_msgs[len(new_overflow_msgs):]:
            await self._delete_text(stale_msg, wait_retry=wait_retry)

        if new_overflow_msgs:
            self._edit_overflow_msgs[self._message_key(primary_msg)] = new_overflow_msgs
        return primary_msg

    async def _upsert_live_message(self, text, wait_retry=True):
        if self.live_msg is None:
            self.live_msg = await self._reply_text(text, wait_retry=wait_retry)
        else:
            self.live_msg = await self._edit_text(self.live_msg, text, wait_retry=wait_retry)


# —— 任务结果消费 ——

async def _stream(dq, msg, session: ChannelSession):
    stream = _TelegramStreamSession(msg)
    await stream.prime()
    try:
        while True:
            try:
                item = await asyncio.to_thread(dq.get, True, _QUEUE_WAIT_SECONDS)
            except Q.Empty:
                continue
            if item.get("type") != "terminal":
                continue
            terminal = item
            status = terminal.get("status")
            if status == "completed":
                # 空摘要（回答里没有 <summary>）不能当成「没有内容」，
                # 否则终端消息永远停在流式过程中的草稿
                raw = terminal_output_text(terminal)
                with output_files(raw, session, terminal.get("files", ())) as attachments:
                    await stream.finalize(terminal_reply_text(terminal) or raw, files=attachments)
                if notice := terminal_attachment_notice(terminal):
                    await stream._reply_text(notice)
            elif status == "waiting":
                event = _extract_ask_user_event(terminal)
                if event:
                    await stream.finish_with_notice("⏸️ 请从下方选项中选择")
                    await _send_ask_user_menu(msg, event, session)
                else:
                    await stream.finish_with_notice(terminal_notice(terminal))
            else:
                await stream.finish_with_notice(terminal_notice(terminal))
            break
    except asyncio.CancelledError:
        await stream.finish_with_notice("⏹️ 已停止")
    except RetryAfter as exc:
        print(f"[TG stream retry_after] {type(exc).__name__}: {exc}", flush=True)
        stream._set_retry_after(exc)
    except Exception as exc:
        print(f"[TG stream error] {type(exc).__name__}: {exc}", flush=True)
        if stream._is_retrying():
            return
        try:
            await stream.finish_with_notice(f"❌ 输出失败: {exc}")
        except RetryAfter as retry_exc:
            print(f"[TG stream error notice retry_after] {type(retry_exc).__name__}: {retry_exc}", flush=True)


# —— 命令处理 ——

def _normalized_command(text):
    parts = (text or "").strip().split(None, 1)
    if not parts:
        return ""
    head = parts[0].lower()
    if head.startswith("/"):
        head = "/" + head[1:].split("@", 1)[0]
    return head + (f" {parts[1].strip()}" if len(parts) > 1 and parts[1].strip() else "")


def _submit(ctx, message, session: ChannelSession, text, *, images=None):
    options = {"images": images} if images else {}
    dq = session.put_task(
        text, source="telegram", prompt_capabilities=(PROMPT_CAPABILITY_FILE_DELIVERY,), **options,
    )
    # PTB owns task lifetime. Only the runtime can authorize and stop a request;
    # user_data is shared by the actor's private chat and all their groups.
    ctx.application.create_task(_stream(dq, message, session))


async def _sync_commands(application):
    await application.bot.set_my_commands([
        BotCommand(command, description) for command, description in TELEGRAM_MENU_COMMANDS
    ])


async def _reply_command_text(message, text):
    for segment in _markdown_safe_segments(text) or ["..."]:
        try:
            await message.reply_text(_to_markdown_v2(segment), parse_mode=ParseMode.MARKDOWN_V2)
        except Exception as exc:
            print(f"[TG command markdown fallback] {type(exc).__name__}: {exc}", flush=True)
            await message.reply_text(segment)


async def handle_msg(update, ctx):
    session = await _bind_update(update)
    if session is not None:
        _submit(ctx, update.message, session, update.message.text)


async def handle_ask_callback(update, ctx):
    bound = await _bound_menu(update, _ask_menu_store, _ASK_CALLBACK_PREFIX)
    if bound is None:
        return
    session, menu_id, event, action = bound
    query = update.callback_query
    candidates = event["candidates"]
    if event.get("multi") and action.startswith(f"{_ASK_TOGGLE_ACTION}:"):
        try:
            selected_idx = int(action.split(":", 1)[1])
            if selected_idx < 0 or selected_idx >= len(candidates):
                raise ValueError
        except ValueError:
            return await query.answer("菜单无效")
        selected = set(event["selected"])
        if selected_idx in selected:
            selected.remove(selected_idx)
        else:
            selected.add(selected_idx)
        event["selected"] = sorted(selected)
        await query.answer()
        return await query.edit_message_reply_markup(
            reply_markup=_build_ask_user_markup(
                menu_id, candidates, multi=True, selected_indexes=event["selected"],
            )
        )
    if action == _ASK_CANCEL_ACTION:
        _ask_menu_store.pop(_menu_owner(session))
        await query.answer()
        await _edit_ask_user_result(query, event, cancelled=True)
        return await query.message.reply_text(_ASK_CANCEL_PROMPT.format(wait_id=event["wait_id"]))
    if event["multi"]:
        if action != _ASK_MULTI_DONE_ACTION:
            return await query.answer("菜单无效")
        selected_indexes = event["selected"]
        if not selected_indexes:
            return await query.answer(_ASK_MULTI_EMPTY_HINT, show_alert=True)
        selected = "; ".join(candidates[idx] for idx in selected_indexes)
    else:
        if not action.isdecimal() or int(action) >= len(candidates):
            return await query.answer("菜单无效")
        selected = candidates[int(action)]
    _ask_menu_store.pop(_menu_owner(session))
    await query.answer()
    await _edit_ask_user_result(query, event, selected=selected)
    _submit(ctx, query.message, session, f"/reply {event['wait_id']} {selected}")


async def _send_llm_menu(message, session: ChannelSession):
    llms = session.list_llms()
    if not llms:
        return await message.reply_text("没有可用模型。")
    menu_id = uuid.uuid4().hex[:16]
    owner = _menu_owner(session)
    _llm_menu_store[owner] = {
        "menu_id": menu_id,
        "indexes": {idx for idx, _, _ in llms},
    }
    try:
        await message.reply_text(
            _LLM_MENU_PROMPT,
            reply_markup=_build_llm_markup(menu_id, llms),
        )
    except Exception as exc:
        if _llm_menu_store.get(owner, {}).get("menu_id") == menu_id:
            _llm_menu_store.pop(owner)
        print(f"[TG llm menu error] {type(exc).__name__}: {exc}", flush=True)
        lines = [f"{'→' if cur else '  '} [{idx}] {name}" for idx, name, cur in llms]
        await message.reply_text("LLMs:\n" + "\n".join(lines))


async def handle_llm_callback(update, ctx):
    bound = await _bound_menu(update, _llm_menu_store, _LLM_CALLBACK_PREFIX)
    if bound is None:
        return
    session, _, menu, action = bound
    query = update.callback_query
    try:
        selected_idx = int(action)
    except (TypeError, ValueError):
        return await query.answer("菜单无效")
    if selected_idx not in menu["indexes"]:
        return await query.answer("菜单已过期", show_alert=True)
    try:
        result = session.command(f"/llm {selected_idx}")
        if session.llm_no != selected_idx:
            return await query.answer(result, show_alert=True)
    except Exception as exc:
        return await query.answer(f"切换失败: {exc}", show_alert=True)
    _llm_menu_store.pop(_menu_owner(session))
    await query.answer(result)
    await query.edit_message_text(result)


async def handle_photo(update, ctx):
    session = await _bind_update(update)
    if session is None:
        return
    message = update.message
    if message.photo:
        media = message.photo[-1]
        suffix, kind = ".jpg", "图片"
    elif message.document:
        media = message.document
        suffix = os.path.splitext(media.file_name or "")[1]
        if not re.fullmatch(r"\.[a-zA-Z0-9]+", suffix):
            suffix = ""
        kind = "文件"
    else:
        return
    # Never let Telegram filenames or file IDs select a path outside this event.
    path = os.path.join(session.media_dir, f"tg_{uuid.uuid4().hex}{suffix}")
    file = await media.get_file()
    await file.download_to_drive(path)
    prompt = f"[TIPS] 收到{kind}{path}"
    prompt += f"\n{message.caption}" if message.caption else ", 请等待下一步指令"
    _submit(ctx, message, session, prompt, images=[path] if message.photo else None)


async def handle_command(update, ctx):
    session = await _bind_update(update)
    if session is None:
        return
    cmd = _normalized_command(update.message.text)
    op = cmd.split()[0] if cmd else ""
    if op == "/help":
        return await update.message.reply_text(HELP_TEXT)
    if op in {"/review", "/reply"}:
        return _submit(ctx, update.message, session, cmd)
    if cmd == "/llm":
        return await _send_llm_menu(update.message, session)
    answer = await asyncio.to_thread(session.command, cmd)
    if op == "/btw":
        return await _reply_command_text(update.message, answer)
    for segment in split_text(answer, MessageLimit.MAX_TEXT_LENGTH):
        await update.message.reply_text(segment)


# —— 主入口 ——

if __name__ == "__main__":
    _LOCK_SOCK = ensure_single_instance(19527, "Telegram")
    require_runtime(
        router,
        "Telegram",
        tg_bot_token=_KEYS.get("tg_bot_token"),
        tg_allowed_users=ALLOWED,
    )
    redirect_log("tgapp.log", "Telegram", ALLOWED)

    proxy = _KEYS.get("proxy")
    if proxy:
        print("proxy:", proxy)
    else:
        print("proxy: <disabled>")

    async def _error_handler(update, context: ContextTypes.DEFAULT_TYPE):
        print(f"[{time.strftime('%m-%d %H:%M')}] TG error: {context.error}", flush=True)

    while True:
        try:
            print(f"TG bot starting... {time.strftime('%m-%d %H:%M')}")
            request_kwargs = dict(
                read_timeout=30, write_timeout=30, connect_timeout=30, pool_timeout=30
            )
            if proxy:
                request_kwargs["proxy"] = proxy
            request = HTTPXRequest(**request_kwargs)
            app = (
                ApplicationBuilder()
                .token(_KEYS["tg_bot_token"])
                .request(request)
                .get_updates_request(request)
                .post_init(_sync_commands)
                .build()
            )
            app.add_handler(CallbackQueryHandler(handle_ask_callback, pattern=r"^ask:"))
            app.add_handler(CallbackQueryHandler(handle_llm_callback, pattern=r"^llm:"))
            app.add_handler(MessageHandler(filters.COMMAND, handle_command))
            app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
            app.add_handler(MessageHandler(filters.Document.ALL, handle_photo))
            app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_msg))
            app.add_error_handler(_error_handler)
            app.run_polling(drop_pending_updates=True, poll_interval=1.0, timeout=30)
        except Exception as e:
            print(f"[{time.strftime('%m-%d %H:%M')}] polling crashed: {e}", flush=True)
            time.sleep(10)
            asyncio.set_event_loop(asyncio.new_event_loop())
