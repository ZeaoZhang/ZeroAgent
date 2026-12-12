"""Bot 前端共享基础设施.

提供基于 ChannelSession 的 AgentBotMixin 以及
文本清理、文件提取、历史恢复等工具函数。
"""

from __future__ import annotations

import ast
import asyncio
from contextlib import nullcontext
from functools import lru_cache
import json
import os
from pathlib import Path
import queue as Q
import re
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
import time
from typing import TYPE_CHECKING

from zero_agent.core.localization import (
    PROMPT_CAPABILITY_FILE_DELIVERY,
    PROMPT_FILE_DELIVERY,
    PromptLocalizer,
)

if TYPE_CHECKING:
    from zero_agent.extensions.builtin.channels.shared.session_router import ChannelSession, SessionRouter


# —— 命令列表 ——

HELP_COMMANDS = (
    ("/help", "显示帮助"),
    ("/status", "查看状态"),
    ("/stop", "停止当前任务"),
    ("/reply <wait_id> <answer>", "回复等待中的问题"),
    ("/cancel", "取消等待或撤回本人排队中的任务"),
    ("/new", "开启新对话并清空当前上下文"),
    ("/restore", "恢复上次对话历史"),
    ("/continue", "列出可恢复会话"),
    ("/continue <id>", "恢复列出的历史会话"),
    ("/btw <q>", "基于已保存对话临时提问，不影响当前任务"),
    ("/review [scope]", "审阅本会话提供的内容"),
    ("/llm", "查看当前模型列表"),
    ("/llm [n]", "切换到第 n 个模型"),
)

TELEGRAM_MENU_COMMANDS = (
    ("help", "显示帮助"),
    ("status", "查看状态"),
    ("stop", "停止当前任务"),
    ("new", "开启新对话并清空当前上下文"),
    ("restore", "恢复上次对话历史"),
    ("continue", "列出可恢复会话；/continue id 恢复指定对话"),
    ("reply", "回复指定待答问题"),
    ("cancel", "取消等待或撤回本人排队中的任务"),
    ("btw", "基于已保存对话临时提问"),
    ("review", "审阅本会话提供的内容"),
    ("llm", "查看模型列表; /llm n 切换到指定模型"),
)


def build_help_text(commands=HELP_COMMANDS) -> str:
    return "📖 命令列表:\n" + "\n".join(f"{cmd} - {desc}" for cmd, desc in commands)


HELP_TEXT = build_help_text()
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif"})
TAG_PATS = [r"<" + t + r">.*?</" + t + r">" for t in ("thinking", "summary", "tool_use", "file_content")]
BOT_CONFIG_ENV = "ZA_BOT_CONFIG_PATH"


RESTORE_BLOCK_RE = re.compile(
    r"^=== (Prompt|Response) ===.*?\n(.*?)(?=^=== (?:Prompt|Response) ===|\Z)",
    re.DOTALL | re.MULTILINE,
)
HISTORY_RE = re.compile(r"<history>\s*(.*?)\s*</history>", re.DOTALL)
SUMMARY_RE = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.DOTALL)


@lru_cache(maxsize=4)
def _legacy_file_delivery_prefix(language: str) -> str:
    """Return old request prefixes so restored history can discard them."""
    return PromptLocalizer(language).text(PROMPT_FILE_DELIVERY)


# —— 文本处理 ——

def clean_reply(text: str) -> str:
    """移除 LLM 响应中的标签噪音."""
    for pat in TAG_PATS:
        text = re.sub(pat, "", text or "", flags=re.DOTALL)
    return re.sub(r"\n{3,}", "\n\n", text).strip() or "..."


def extract_files(text: str) -> list:
    """从文本中提取显式标记的相对文件路径: [FILE:path]."""
    refs = re.findall(r"\[FILE:([^\]\r\n]+)\]", text or "")
    return [
        ref.strip()
        for ref in refs
        if ref.strip()
        and not ref.strip().startswith(("/", "\\"))
        and not re.match(r"^[a-z]:", ref.strip(), re.IGNORECASE)
        and not re.match(r"^[a-z][a-z\d+.-]*:", ref.strip(), re.IGNORECASE)
        and ".." not in ref.strip().replace("\\", "/").split("/")
    ]


def runner_workspace_dir(runner) -> str:
    """Return an absolute workspace path for a runner, if available."""
    config = getattr(runner, "config", None)
    workspace = getattr(config, "workspace_dir", None)
    return os.path.abspath(os.path.expanduser(str(workspace))) if workspace else os.getcwd()


def resolve_output_files(
    text: str,
    *,
    workspace_dir: str | os.PathLike | None = None,
    fallback_dirs=(),
) -> list[str]:
    """Resolve output file references relative to a runner workspace and legacy roots."""
    roots = []
    workspace_root = None
    if workspace_dir:
        workspace_root = Path(os.path.abspath(os.path.expanduser(os.fspath(workspace_dir)))).resolve()
        roots.append(os.fspath(workspace_root))
    else:
        workspace_root = Path.cwd().resolve()
        roots.append(os.fspath(workspace_root))
    roots.extend(os.path.abspath(os.path.expanduser(os.fspath(root))) for root in fallback_dirs if root)
    restrict_to_roots = bool(workspace_dir or fallback_dirs)
    allowed_roots = []
    for root in roots:
        try:
            resolved_root = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved_root.is_dir():
            allowed_roots.append(resolved_root)

    resolved, seen = [], set()
    refs = [(path, True) for path in extract_files(text)]
    for raw_path, explicit in refs:
        raw_path = raw_path.strip().strip("<>").strip()
        if not raw_path or re.match(r"^(?:https?|data|blob):", raw_path, re.IGNORECASE):
            continue
        candidate_path = Path(raw_path).expanduser()
        candidates = [candidate_path] if candidate_path.is_absolute() else [Path(root) / candidate_path for root in roots]
        for candidate in candidates:
            try:
                path = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if not path.is_file():
                continue
            if restrict_to_roots:
                in_allowed_root = False
                for root in allowed_roots:
                    try:
                        path.relative_to(root)
                        in_allowed_root = True
                        break
                    except ValueError:
                        continue
                if not in_allowed_root:
                    continue
            if not explicit and workspace_dir:
                try:
                    path.relative_to(workspace_root)
                except ValueError:
                    continue
            normalized = os.fspath(path)
            if normalized not in seen:
                resolved.append(normalized)
                seen.add(normalized)
            break
    return resolved


class OutputFiles:
    """Request-owned copies outside the model's workspace, with original basenames."""

    def __init__(self):
        self._directory = TemporaryDirectory(prefix="za-channel-output-")
        self.paths: list[str] = []

    def capture(self, name, stream):
        directory = Path(self._directory.name) / str(len(self.paths))
        directory.mkdir()
        target = directory / name
        with target.open("xb") as copy:
            shutil.copyfileobj(stream, copy)
        self.paths.append(str(target))

    def __enter__(self):
        return self.paths

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._directory.cleanup()


def snapshot_output_files(text, workspace_dir, *, exclude=()) -> OutputFiles | None:
    if not workspace_dir:
        return None
    from zero_agent.runners.channel_agent import open_workspace_attachment

    root = Path(workspace_dir)
    files = None
    seen = {Path(path) for path in exclude}
    for name in extract_files(text):
        relative = Path(name)
        path = root / relative
        if path in seen:
            continue
        try:
            # Use the same secure opener as file_read, and copy from the validated fd.
            stream = open_workspace_attachment(root, name)
        except (OSError, ValueError):
            continue
        with stream:
            if files is None:
                files = OutputFiles()
            try:
                files.capture(relative.name, stream)
            except BaseException:
                files.close()
                raise
        seen.add(path)
    return files


def output_files(raw_text, session, files):
    """Use the request's snapshot or capture once for a direct send_done call."""
    if files is None:
        files = snapshot_output_files(raw_text, session.workspace_dir)
    return files if isinstance(files, OutputFiles) else nullcontext(files or ())


def strip_files(text: str) -> str:
    """移除文本中的 [FILE:path] 引用."""
    return re.sub(r"\[FILE:[^\]]+\]", "", text or "").strip()


def split_text(text: str, limit: int) -> list:
    """按长度限制分割文本, 尽量在换行处断开."""
    text, parts = (text or "").strip() or "...", []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit * 0.6:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return parts + ([text] if text else []) or ["..."]


def build_done_text(raw_text: str, *, workspace_dir=None, fallback_dirs=()) -> str:
    """从 raw LLM 输出构建最终展示文本."""
    files = resolve_output_files(
        raw_text, workspace_dir=workspace_dir, fallback_dirs=fallback_dirs,
    )
    return _format_done_text(raw_text, files)


def _format_done_text(raw_text, files):
    body = strip_files(clean_reply(raw_text))
    if files:
        names = " · ".join(Path(path).name for path in files)
        body = (body + "\n\n" if body else "") + f"📎 {names}"
    return body or "..."


def resolve_done_display(
    raw_text: str,
    display_text: str | None,
    *,
    workspace_dir=None,
    fallback_dirs=(),
) -> str:
    """选择「任务完成」消息的正文.

    ``display_text`` 是模型自己写的 ``<summary>`` 摘要。大量回答根本不带摘要，
    此时必须退回清理后的原始回答：否则完成消息正文为空，用户永远只看到
    「思考中...」，任务结果被静默丢弃。

    Args:
        raw_text: Agent 的原始输出文本.
        display_text: 模型摘要；None 或空串表示没有摘要.
        workspace_dir: 解析 [FILE:...] 的工作目录.
        fallback_dirs: 额外的文件解析目录.

    Returns:
        展示正文；``build_done_text`` 保证非空（兜底 ``"..."``）.
    """
    if isinstance(display_text, str) and display_text.strip():
        return display_text
    return build_done_text(
        raw_text, workspace_dir=workspace_dir, fallback_dirs=fallback_dirs,
    )


def extract_waiting_event(item: dict) -> dict | None:
    """Normalize a waiting terminal payload into a bot-friendly prompt."""
    if item.get("type") != "terminal" or item.get("status") != "waiting":
        return None
    payload = item.get("data")
    if not isinstance(payload, dict):
        payload = {}
    if payload.get("status") == "INTERRUPT" and payload.get("intent") == "HUMAN_INTERVENTION":
        nested = payload.get("data")
        payload = nested if isinstance(nested, dict) else {}
    raw_candidates = payload.get("candidates") or []
    if not isinstance(raw_candidates, (list, tuple)):
        raw_candidates = []
    candidates = [str(value).strip() for value in raw_candidates if str(value).strip()]
    question = str(
        payload.get("question") or item.get("text") or "请提供下一步输入。"
    ).strip() or "请提供下一步输入。"
    return {"question": question, "candidates": candidates}


def terminal_notice(item: dict) -> str:
    """Render non-success terminal states without implying completion."""
    status = str(item.get("status") or "failed")
    reason = str(item.get("reason") or "unknown").strip() or "unknown"
    if status == "waiting":
        event = extract_waiting_event(item) or {
            "question": "请提供下一步输入。",
            "candidates": [],
        }
        lines = [f"⏸️ {event['question']}"]
        lines.extend(f"{idx}. {candidate}" for idx, candidate in enumerate(event["candidates"], 1))
        if wait_id := item.get("wait_id"):
            lines.append(f"请回复: /reply {wait_id} <回答>")
        return "\n".join(lines)
    if status == "cancelled":
        return "⏹️ 已停止"
    if status == "budget_exhausted":
        return f"⚠️ 达到轮次/重试预算，任务未完成（{reason}）"
    if status == "protocol_error":
        return f"❌ 协议错误（{reason}）"
    if status == "failed":
        return f"❌ 任务失败（{reason}）"
    return f"❌ 未知终态 {status}（{reason}）"


def terminal_attachment_notice(item: dict) -> str:
    return "⚠️ 无法准备发送任务附件。" if item.get("attachment_error") else ""


def terminal_reply_text(item: dict) -> str:
    """Return only model-authored summaries; never fall back to execution output."""
    if not isinstance(item, dict):
        return ""
    summary = item.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    certificate = item.get("certificate") if isinstance(item, dict) else None
    if isinstance(certificate, dict):
        final_text = certificate.get("final_text")
    else:
        final_text = getattr(certificate, "final_text", None)
    source = final_text if isinstance(final_text, str) else str(item.get("text") or "")
    summaries = re.findall(
        r"<\s*summary\b[^>]*>([\s\S]*?)<\s*/\s*summary\s*>",
        source,
        re.IGNORECASE,
    )
    return "\n".join(value.strip() for value in summaries if value.strip())


def terminal_output_text(item: dict) -> str:
    """Return the raw completed answer for file-marker and attachment handling."""
    if not isinstance(item, dict):
        return ""
    certificate = item.get("certificate")
    final_text = (
        certificate.get("final_text")
        if isinstance(certificate, dict)
        else getattr(certificate, "final_text", None)
    )
    return final_text if isinstance(final_text, str) else str(item.get("text") or "")


# —— 历史恢复 ——

def _restore_text_pairs(content: str) -> list | None:
    """尝试从旧格式 (=== USER === / === Response ===) 恢复文本对话."""
    users = re.findall(r"=== USER ===\n(.+?)(?==== |$)", content, re.DOTALL)
    resps = re.findall(r"=== Response ===.*?\n(.+?)(?==== Prompt|$)", content, re.DOTALL)
    if not users or not resps:
        return None
    restored = []
    for u, r in zip(users, resps):
        u, r = u.strip(), r.strip()[:500]
        if u and r:
            restored.extend([f"[USER]: {u}", f"[Agent] {r}"])
    return restored or None


def _native_prompt_obj(prompt_body: str) -> dict | None:
    try:
        prompt = json.loads(prompt_body)
    except Exception:
        return None
    if not isinstance(prompt, dict) or prompt.get("role") != "user":
        return None
    if not isinstance(prompt.get("content"), list):
        return None
    return prompt


def _native_prompt_text(prompt: dict) -> str:
    texts = []
    for block in prompt.get("content", []):
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            if isinstance(text, str) and text.strip():
                texts.append(text)
    return "\n".join(texts).strip()


def _native_history_lines(prompt_text: str) -> list:
    match = HISTORY_RE.search(prompt_text or "")
    if not match:
        return []
    restored = []
    for line in match.group(1).splitlines():
        line = line.strip()
        if line.startswith("[USER]: ") or line.startswith("[Agent] "):
            restored.append(line)
    return restored


def _native_first_user_line(prompt_text: str) -> str:
    text = (prompt_text or "").strip()
    if not text or "<history>" in text or text.startswith("### [WORKING MEMORY]"):
        return ""
    for language in ("zh", "en"):
        hint = _legacy_file_delivery_prefix(language)
        if text.startswith(hint):
            text = text[len(hint):].lstrip()
            break
    if "### 用户当前消息" in text:
        text = text.split("### 用户当前消息", 1)[-1].strip()
    return text


def _native_response_summary(response_body: str) -> str:
    try:
        blocks = ast.literal_eval((response_body or "").strip())
    except Exception:
        return ""
    if not isinstance(blocks, list):
        return ""
    text_parts = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            if isinstance(text, str) and text:
                text_parts.append(text)
    match = SUMMARY_RE.search("\n".join(text_parts))
    return (match.group(1).strip() if match else "")[:500]


def _restore_native_history(content: str) -> list | None:
    """尝试从 native 格式 (JSON prompt + ast.literal_eval response) 恢复对话."""
    blocks = RESTORE_BLOCK_RE.findall(content or "")
    if not blocks:
        return None
    pairs = []
    pending_prompt = None
    for label, body in blocks:
        if label == "Prompt":
            pending_prompt = body
        elif pending_prompt is not None:
            pairs.append((pending_prompt, body))
            pending_prompt = None
    for prompt_body, response_body in reversed(pairs):
        prompt = _native_prompt_obj(prompt_body)
        if prompt is None:
            continue
        prompt_text = _native_prompt_text(prompt)
        restored = list(_native_history_lines(prompt_text))
        if restored:
            summary = _native_response_summary(response_body)
            summary_line = f"[Agent] {summary}" if summary else ""
            if summary_line and (not restored or restored[-1] != summary_line):
                restored.append(summary_line)
            return restored
        user_text = _native_first_user_line(prompt_text)
        summary = _native_response_summary(response_body)
        if user_text and summary:
            return [f"[USER]: {user_text}", f"[Agent] {summary}"]
    return None



# —— 访问控制 ——

def public_access(allowed: set) -> bool:
    """Only an explicit ``*`` grants public access; an empty list denies all."""
    return "*" in allowed


def group_chats_allowed() -> bool:
    """Group chats stay closed unless ZA_ALLOW_GROUP_CHATS opts in."""
    return os.environ.get("ZA_ALLOW_GROUP_CHATS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def to_allowed_set(value) -> set:
    if value is None:
        return set()
    if isinstance(value, str):
        value = [value]
    return {str(x).strip() for x in value if str(x).strip()}


def allowed_label(allowed: set) -> str:
    return "public" if public_access(allowed) else str(sorted(allowed))



def channel_is_linked(source: str) -> bool:
    """Return whether a bot source may send new work to ZeroAgent."""
    from zero_agent.extensions.builtin.channels.control import is_channel_linked

    try:
        return is_channel_linked(source)
    except KeyError:
        return True

# —— 单实例锁 ——

def ensure_single_instance(port: int, label: str):
    """通过绑定端口确保只有一个 bot 实例运行."""
    try:
        lock_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lock_sock.bind(("127.0.0.1", port))
        return lock_sock
    except OSError:
        print(f"[{label}] Another instance is already running, skipping...")
        sys.exit(1)


# —— 运行时检查 ——

def require_runtime(runner, label: str, **required) -> None:
    """验证必需的运行时配置已就绪."""
    missing = [k for k, v in required.items() if not v]
    if missing:
        print(
            f"[{label}] ERROR: please set {', '.join(missing)} "
            f"in ${BOT_CONFIG_ENV} or environment variables"
        )
        sys.exit(1)
    if not runner.llmclient:
        print(f"[{label}] ERROR: no usable LLM backend found")
        sys.exit(1)


# —— 日志重定向 ——

# 渠道日志历史上落在 ``zero_agent/temp``（旧 ``bots/`` 布局时代）。provider 下沉
# 后不能再按脚本目录层数推导，否则日志会漂到渠道包内部。
_PACKAGE_TEMP_DIR = str(Path(__file__).resolve().parents[3] / "temp")


def log_dir() -> str:
    """Return the directory channel provider logs are written to."""

    return _PACKAGE_TEMP_DIR


def redirect_log(log_name: str, label: str, allowed: set) -> None:
    """将 stdout/stderr 重定向到日志文件."""
    log_dir_path = log_dir()
    os.makedirs(log_dir_path, exist_ok=True)
    logf = open(os.path.join(log_dir_path, log_name), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = logf
    print(f"[NEW] {label} process starting, the above are history infos ...")
    print(f"[{label}] allow list: {allowed_label(allowed)}")


# —— 配置加载 ——

def bot_config_source() -> str:
    """Return the active bot config source label."""
    from zero_agent.extensions.builtin.channels.config import bot_config_source as _bot_config_source

    return _bot_config_source()


def load_keys() -> dict:
    """Load bot runtime keys from the canonical channel config module."""
    from zero_agent.extensions.builtin.channels.config import load_keys as _load_keys

    return _load_keys()


# —— 扩展命令分派 ——


def handle_extension_channel_command(runner, cmd):
    """执行匹配的 ``scope="channel"`` 扩展命令.

    内置命令优先（调用方在全部内置分支之后才调用本函数），扩展只补充自己的
    命令；命令表来自运行时，扩展卸载后自动消失。

    Args:
        runner: ``AgentRunner``；其 ``_agent`` 上挂着扩展运行时.
        cmd: 用户输入的整条命令（含前导 ``/``）.

    Returns:
        命令回复文本；没有匹配的扩展命令时返回 ``None``.
    """

    agent = getattr(runner, "_agent", None)
    extensions = getattr(agent, "extensions", None)
    iter_commands = getattr(extensions, "iter_commands", None)
    if not callable(iter_commands):
        return None
    parts = (cmd or "").split(maxsplit=1)
    if not parts:
        return None
    op = parts[0].lstrip("/").lower()
    args = parts[1] if len(parts) > 1 else ""
    try:
        specs = iter_commands(scope="channel")
    except Exception:
        return None
    for spec in specs:
        names = {spec.name.lower(), *(alias.lower() for alias in spec.aliases)}
        if op in names:
            return str(spec.handler(args, agent) or "")
    return None


# —— AgentBotMixin ——

class AgentBotMixin:
    """Bot 前端 mixin, 提供命令处理和 agent 交互.

    每条消息绑定独立的 ChannelSession，不在 bot 上保存当前会话。
    子类需实现 send_text() 和 (可选) send_done().

    Attributes:
        label: bot 标签 (用于日志).
        source: 任务来源标识 (e.g. "telegram", "discord").
        split_limit: 单条消息长度上限.
        ping_interval: 处理中超时提醒间隔 (秒).
    """

    label = "Chat"
    source = "chat"
    split_limit = 1500
    ping_interval = 20
    thinking_text = "思考中..."

    def __init__(self, router: SessionRouter, user_tasks: dict):
        """Track live requests separately even when they share a conversation."""
        self.router = router
        self.user_tasks = user_tasks

    async def send_text(self, chat_id, content, **ctx):
        """发送文本消息 (子类必须实现)."""
        raise NotImplementedError

    def _done_text(self, raw_text, display_text, files):
        if isinstance(display_text, str) and display_text.strip():
            return display_text
        return _format_done_text(raw_text, files)

    async def send_done(self, chat_id, raw_text, *, session: ChannelSession | None = None,
                        display_text=None, files=None, **ctx):
        """Send the completed response with its request-owned attachments."""
        if session is None:
            session = self.router.bind(chat_id, chat_id)
        with output_files(raw_text, session, files) as attachments:
            body = self._done_text(raw_text, display_text, attachments)
            if body:
                await self.send_text(chat_id, body, **ctx)
            send_file = getattr(self, "send_file", None)
            if send_file:
                for path in attachments:
                    try:
                        await send_file(chat_id, path, **ctx)
                    except Exception as exc:
                        print(f"[{self.label}] failed to send file {path}: {exc}")

    async def handle_command(self, chat_id, cmd, *, session: ChannelSession | None = None, **ctx):
        if not channel_is_linked(self.source):
            return None
        if session is None:
            session = self.router.bind(chat_id, chat_id)
        parts = (cmd or "").split(maxsplit=1)
        op = parts[0].lower() if parts else ""

        if op == "/help":
            return await self.send_text(chat_id, HELP_TEXT, **ctx)
        if op in ("/reply", "/review"):
            return await self.run_agent(chat_id, cmd, session=session, **ctx)
        answer = await asyncio.to_thread(session.command, cmd)
        return await self.send_text(chat_id, answer, **ctx)

    def run_agent(self, chat_id, text, *, session: ChannelSession | None = None, images=None, **ctx):
        if not channel_is_linked(self.source):
            return asyncio.sleep(0)
        if session is None:
            session = self.router.bind(chat_id, chat_id)
        # Bind and admit before scheduling a coroutine or sending progress.
        options = {"images": images} if images else {}
        dq = session.put_task(
            text, source=self.source,
            prompt_capabilities=(PROMPT_CAPABILITY_FILE_DELIVERY,), **options,
        )
        return self._deliver_task(chat_id, session, dq, **ctx)

    async def _deliver_task(self, chat_id, session, dq, **ctx):
        task = asyncio.current_task()
        self.user_tasks[task] = (chat_id, session)

        async def progress(text):
            try:
                await self.send_text(chat_id, text, **ctx)
            except Exception as exc:
                print(f"[{self.label}] progress reply failed: {type(exc).__name__}")

        try:
            await progress(self.thinking_text)
            last_ping = time.monotonic()
            while True:
                try:
                    item = await asyncio.to_thread(dq.get, True, 3)
                except Q.Empty:
                    if self.ping_interval and time.monotonic() - last_ping > self.ping_interval and session.is_running:
                        await progress("⏳ 还在处理中, 请稍等...")
                        last_ping = time.monotonic()
                    continue
                if item.get("type") != "terminal":
                    continue
                if item.get("status") == "completed":
                    await self.send_done(
                        chat_id,
                        terminal_output_text(item),
                        session=session,
                        display_text=terminal_reply_text(item),
                        files=item.get("files", ()),
                        **ctx,
                    )
                    if notice := terminal_attachment_notice(item):
                        await self.send_text(chat_id, notice, **ctx)
                else:
                    await self.send_text(chat_id, terminal_notice(item), **ctx)
                break
        except Exception as e:
            import traceback
            print(f"[{self.label}] run_agent error: {e}")
            traceback.print_exc()
            await self.send_text(chat_id, f"❌ 错误: {e}", **ctx)
        finally:
            self.user_tasks.pop(task, None)
