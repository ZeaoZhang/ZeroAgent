"""文件操作工具.

file_read: 读取文件内容，支持行号范围、关键词搜索、行号显示.
file_write: 创建/覆盖/追加文件内容，支持 {{file:...}} 引用展开.
file_patch: 精准替换文件中的唯一文本块.
"""

from __future__ import annotations

import collections
import difflib
import itertools
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Generator, Optional

from zero_agent.core.config import AgentConfig
from zero_agent.core.safety import write_denial
from zero_agent.core.types import StepAction, StepOutcome
from zero_agent.memory.journal import FILES as MEMORY_FILES
from zero_agent.memory.manager import MemoryManager
from zero_agent.tools.registry import ToolRegistry
from zero_agent.utils.files import expand_file_refs, expand_tool_path, resolve_file_path
from zero_agent.utils.text import smart_format


def _t(zh: str, en: str, lang: str) -> str:
    """根据语言选择中文或英文文本."""
    return zh if lang == "zh" else en


# 已读取过的目录集合，用于 file_read 的文件推荐
_read_dirs: set = set()


def file_read(
    path: str,
    start: int = 1,
    keyword: Optional[str] = None,
    count: int = 200,
    show_linenos: bool = True,
    *,
    opener: Callable[[str, int], int] | None = None,
) -> str:
    """读取文件内容，支持行范围、关键词搜索和行号显示.

    Args:
        path: 文件路径.
        start: 起始行号（从 1 开始）.
        keyword: 可选关键词，返回第一个匹配行附近的内容.
        count: 最大返回行数.
        show_linenos: 是否显示行号前缀.
        opener: Optional scoped file opener. Scoped reads never track or search host directories.

    Returns:
        格式化的文件内容字符串，出错时返回以 "Error:" 开头的描述.
    """
    # open(int) consumes a process descriptor and bypasses the opener entirely.
    if opener is not None and not isinstance(path, str):
        return "Error: Expected a file path"
    try:
        with open(path, "r", encoding="utf-8", errors="replace", opener=opener) as f:
            stream = ((i, line.rstrip("\r\n")) for i, line in enumerate(f, 1))
            stream = itertools.dropwhile(lambda x: x[0] < start, stream)

            if keyword:
                before: collections.deque = collections.deque(maxlen=count // 3)
                for i, line in stream:
                    if keyword.lower() in line.lower():
                        res = list(before) + [(i, line)] + list(
                            itertools.islice(stream, count - len(before) - 1)
                        )
                        break
                    before.append((i, line))
                else:
                    return (
                        f"Keyword '{keyword}' not found after line {start}. "
                        f"Falling back to content from line {start}:\n\n"
                        + file_read(path, start, None, count, show_linenos, opener=opener)
                    )
            else:
                res = list(itertools.islice(stream, count))

            realcnt = len(res)
            L_MAX = min(max(100, 256000 // max(realcnt, 1)), 8000)
            TAG = " ... [TRUNCATED]"

            remaining = sum(1 for _ in itertools.islice(stream, 5000))
            total_lines = (res[0][0] - 1 if res else start - 1) + realcnt + remaining
            tl_str = f"{total_lines}+" if remaining >= 5000 else str(total_lines)
            partial = total_lines > realcnt

            total_tag = (
                f"[FILE] {tl_str} lines"
                + (f" | PARTIAL showing {realcnt}; assess need for more" if partial else "")
                + "\n"
            )

            res = [(i, line if len(line) <= L_MAX else line[:L_MAX] + TAG) for i, line in res]
            result = "\n".join(f"{i}|{line}" if show_linenos else line for i, line in res)

            if show_linenos:
                result = total_tag + result
            elif partial:
                result += f"\n\n[FILE PARTIAL: showing {realcnt}/{tl_str} lines; assess need for more]"

            if opener is None:
                _read_dirs.add(os.path.dirname(os.path.abspath(path)))
            return result

    except FileNotFoundError:
        msg = f"Error: File not found: {path}"
        if opener is not None:
            return msg
        try:
            tgt = os.path.basename(path)
            scan = os.path.dirname(os.path.dirname(os.path.abspath(path)))
            roots = [scan] + [d for d in _read_dirs if not d.startswith(scan)]
            cands = list(
                itertools.islice(
                    (c for base in roots for c in _scan_files(base)), 2000
                )
            )
            top = sorted(
                [
                    (difflib.SequenceMatcher(None, tgt.lower(), c[0].lower()).ratio(), c)
                    for c in cands[:2000]
                ],
                key=lambda x: -x[0],
            )[:5]
            top = [(s, c) for s, c in top if s > 0.3]
            if top:
                msg += "\n\nDid you mean:\n" + "\n".join(
                    f"  {c[1]}  ({s:.0%})" for s, c in top
                )
        except Exception:
            pass
        return msg
    except Exception as e:
        return f"Error: {str(e)}"


def _scan_files(base: str, depth: int = 2):
    """递归扫描目录下的文件，用于 file_read 的文件推荐.

    Args:
        base: 起始目录.
        depth: 递归深度.

    Yields:
        (文件名, 完整路径) 元组.
    """
    try:
        for entry in os.scandir(base):
            if entry.is_file():
                yield (entry.name, entry.path)
            elif depth > 0 and entry.is_dir(follow_symlinks=False):
                yield from _scan_files(entry.path, depth - 1)
    except (PermissionError, OSError):
        pass


_PATCH_NEWLINE = re.compile(r"\r\n|\r(?!\n)|(?<!\r)\n")


def replace_file_patch(full_text: str, old_content: str, new_content: str) -> str:
    """Replace one exact text block while preserving the file's line endings."""
    if not old_content:
        raise ValueError("old_content 为空，请确认 arguments")
    pattern = "(?:" + _PATCH_NEWLINE.pattern + ")"
    needle = pattern.join(re.escape(part) for part in _PATCH_NEWLINE.split(old_content))
    matches = re.finditer(needle, full_text)
    match = next(matches, None)
    if match is None:
        raise ValueError(
            "未找到匹配的旧文本块，建议：先用 file_read 确认当前内容，"
            "再分小段进行 patch。若多次失败则询问用户，"
            "严禁自行使用 overwrite 或代码替换。"
        )
    count = 1 + sum(1 for _ in matches)
    if count > 1:
        raise ValueError(
            f"找到 {count} 处匹配，无法确定唯一位置。"
            "请提供更长、更具体的旧文本块以确保唯一性。"
            "建议：包含上下文行来增强特征，或分小段逐个修改。"
        )
    replacement = new_content
    if "\n" in replacement or "\r" in replacement:
        newline = _PATCH_NEWLINE.search(match[0]) or _PATCH_NEWLINE.search(full_text, match.end())
        if newline is None:
            newline = _PATCH_NEWLINE.search(full_text)
        replacement = _PATCH_NEWLINE.sub(newline[0] if newline else "\n", replacement)
    return full_text[:match.start()] + replacement + full_text[match.end():]


def file_patch(
    path: str, old_content: str, new_content: str, *,
    memory: MemoryManager | None = None, task_id: str = "",
) -> dict:
    """在文件中精准替换唯一的文本块.

    Args:
        path: 文件路径.
        old_content: 待替换的旧文本块，必须在文件中唯一匹配.
        new_content: 替换后的新文本块.

    Returns:
        {"status": "success"|"error", "msg": str}
    """
    def patch(full_text: str | None) -> str:
        if full_text is None:
            raise ValueError("文件不存在")
        return replace_file_patch(full_text, old_content, new_content)

    try:
        if memory is not None:
            memory.edit_from_tool(Path(path).name, patch, tool="file_patch", task_id=task_id)
        else:
            target = Path(path).resolve()
            original = target.read_bytes().decode("utf-8") if target.exists() else None
            updated = patch(original)
            target.write_bytes(updated.encode("utf-8"))
        return {"status": "success", "msg": "文件局部修改成功"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


def register_file_tools(registry: ToolRegistry, config: AgentConfig) -> None:
    """注册文件操作工具到 ToolRegistry.

    Args:
        registry: 工具注册中心.
        config: Agent 配置.
    """
    from zero_agent.tools.registry import ToolDefinition

    lang = config.resolved_tool_language

    registry.register(ToolDefinition(
        name="file_read",
        description=_t(
            "读取文件内容。建议在修改文件前先读取，以确保获取最新的上下文和行号。支持分页读取或关键字搜索",
            "Read file. Read before modify for latest context and line numbers",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": _t(
                        "文件相对或绝对路径",
                        "Relative or absolute",
                        lang,
                    ),
                },
                "start": {
                    "type": "integer",
                    "description": _t(
                        "起始行号（从 1 开始）",
                        "Start line number (1-based)",
                        lang,
                    ),
                },
                "count": {
                    "type": "integer",
                    "description": _t(
                        "读取的行数",
                        "Number of lines to read",
                        lang,
                    ),
                    "default": 200,
                },
                "keyword": {
                    "type": "string",
                    "description": _t(
                        "可选搜索关键字。如果提供，将返回第一个匹配项（忽略大小写）及其周边的内容",
                        "[Optional] If provided, returns first match (case-insensitive) with context",
                        lang,
                    ),
                },
                "show_linenos": {
                    "type": "boolean",
                    "description": _t(
                        "是否显示行号，建议开启以辅助 file_patch 定位",
                        "Show line numbers",
                        lang,
                    ),
                    "default": True,
                },
            },
        },
        handler=_make_file_read_handler(config),
        evidence_kind="read",
        category="file",
        effects=("read",),
    ))

    registry.register(ToolDefinition(
        name="file_patch",
        description=_t(
            "精细化局部文件修改。在文件中寻找唯一的 old_content 块并替换为 new_content。"
            "要求 old_content 必须在文件中唯一存在，且空格、缩进、换行必须与原文件完全一致。"
            "如果匹配失败，请使用 file_read 重新确认文件内容",
            "Replace unique old_content with new_content. Exact match required "
            "(whitespace/indentation). On failure, file_read to recheck",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": _t("文件路径", "File path", lang),
                },
                "old_content": {
                    "type": "string",
                    "description": _t(
                        "文件中需要被替换的原始文本块（需确保唯一性）",
                        "Original text block to replace (must be unique)",
                        lang,
                    ),
                },
                "new_content": {
                    "type": "string",
                    "description": _t(
                        "替换后的新文本内容。支持 {{file:路径:起始行:结束行}} 语法引用文件内容，写入前自动展开",
                        "New content. Supports {{file:path:startLine:endLine}} to ref file lines, auto-expanded",
                        lang,
                    ),
                },
            },
        },
        handler=_make_file_patch_handler(config),
        evidence_kind="write",
        category="file",
        effects=("write",),
        write_path_keys=("path",),
    ))

    registry.register(ToolDefinition(
        name="file_write",
        description=_t(
            "用于文件的新建、全量覆盖或追加写入。对于精细的代码修改，应优先使用 file_patch。"
            "长代码或临时脚本请写入 scripts/（如 scripts/za_tmp.py），内容很长时分块并用 append，"
            "随后用 code_run 的 script_path 执行。"
            "必须在原生工具参数 content 中提供完整写入内容；不会从回复正文、代码块或标签中提取内容。"
            "写入内容支持 {{file:路径:起始行:结束行}} 语法引用文件片段，写入前自动展开",
            "Create/overwrite/append files. HUGE edits ONLY. Provide the complete "
            "long scripts or temporary programs under scripts/ (for example "
            "scripts/za_tmp.py), append large content in chunks, then run with "
            "code_run script_path. "
            "file text in the native content argument; reply-body text, code "
            "fences, or tags are ignored. Supports "
            "{{file:path:startLine:endLine}}, auto-expanded",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": _t(
                        "文件路径；临时脚本推荐使用 scripts/za_tmp.py",
                        "File path; use scripts/za_tmp.py for temporary scripts",
                        lang,
                    ),
                },
                "content": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["overwrite", "append", "prepend"],
                    "description": _t(
                        "写入模式覆盖、追加或在开头追加",
                        "Write mode",
                        lang,
                    ),
                    "default": "overwrite",
                },
            },
            "required": ["path", "content"],
        },
        handler=_make_file_write_handler(config),
        evidence_kind="write",
        category="file",
        effects=("write",),
        write_path_keys=("path",),
    ))


def _is_under_dir(path: str, directory: str) -> bool:
    """Return True when path is inside directory or is directory itself."""
    try:
        return os.path.commonpath(
            [os.path.abspath(path), os.path.abspath(directory)]
        ) == os.path.abspath(directory)
    except ValueError:
        return False


def _make_file_read_handler(config: AgentConfig):
    """创建 file_read 的 ToolHandler 适配器."""
    def _handler(
        args: Dict[str, Any],
        _response: Any,
        handler: Any,
    ) -> Generator[str, None, str | StepOutcome]:
        path = resolve_file_path(args.get("path", ""), config)
        yield f"[Action] Reading file: {path}\n"
        start = args.get("start", 1)
        count = args.get("count", 200)
        keyword = args.get("keyword")
        show_linenos = args.get("show_linenos", True)
        cache = getattr(handler, "_file_read_cache", None)
        cache_key = (path, str(start), str(count), str(keyword), bool(show_linenos))
        try:
            stat = os.stat(path)
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError:
            signature = None
        turn = int(getattr(handler, "current_turn", 0))
        previous = cache.get(cache_key) if isinstance(cache, dict) else None
        if (
            signature is not None
            and previous is not None
            and previous[0] == signature
        ):
            return StepOutcome(
                {
                    "status": "duplicate",
                    "path": path,
                    "previous_turn": previous[1],
                    "message": "This exact file range is unchanged. Use the earlier result or read a different range.",
                },
                action=StepAction.CONTINUE,
            )
        result = file_read(
            path, start=start, keyword=keyword,
            count=count, show_linenos=show_linenos,
        )
        if " ... [TRUNCATED]" in result:
            result += "\n\n（某些行被截断，如需完整内容可改用 code_run 读取）"
        next_prompt_suffix = None
        # SOP 读取提示
        is_memory_path = _is_under_dir(path, config.memory_dir)
        if is_memory_path and not result.startswith("Error:"):
            from zero_agent.utils.memory_stats import log_memory_access
            log_memory_access(path, stats_dir=config.memory_dir)
        if (
            ("memory" in path or "sop" in path)
            and not result.startswith("Error:")
        ):
            next_prompt_suffix = (
                "\n[SYSTEM TIPS] 正在读取记忆或SOP文件，若决定按sop执行请提取"
                "sop中的关键点（特别是靠后的）update working memory."
            )
        maxlen = 15000 // max(args.get("_tool_num", 1), 1)
        result = smart_format(
            result, max_str_len=maxlen, omit_str="\n\n[omitted long content]\n\n"
        )
        if signature is not None and not result.startswith("Error:") and isinstance(cache, dict):
            try:
                after = os.stat(path)
                after_signature = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            except OSError:
                after_signature = None
            if after_signature == signature:
                cache[cache_key] = (signature, turn)
        if next_prompt_suffix is not None:
            return StepOutcome(
                result,
                next_prompt_suffix=next_prompt_suffix,
                action=StepAction.CONTINUE,
            )
        return result
    return _handler


def _record_assistant_write(config: AgentConfig, path: str, tool: str) -> None:
    """Mark a file-tool write to a self-mod target as assistant-originated."""

    try:
        from zero_agent.release.provenance import record_assistant_write
        from zero_agent.utils.files import project_root

        record_assistant_write(
            path,
            home=getattr(config, "extensions_home", None),
            project_root_path=project_root(),
            memory_dir=getattr(config, "memory_dir", None),
            tool=tool,
        )
    except Exception:  # noqa: BLE001 - provenance must never break a write
        return


def _memory_writer(config: AgentConfig, path: str) -> MemoryManager | None:
    root = Path(config.memory_dir).resolve()
    target = Path(path)
    resolved = target.resolve()
    for candidate in (target.parent.resolve() / target.name, resolved):
        if candidate.parent != root:
            continue
        if candidate.name == "preferences.db" or candidate.name.startswith("preferences.db-"):
            raise ValueError("use memory_profile to edit preferences")
        if candidate.name in MEMORY_FILES:
            if target.is_symlink():
                raise ValueError("cannot edit linked memory files")
            return MemoryManager(str(root), config.workspace_dir)
    return None


def _task_id(handler: Any) -> str:
    return str(getattr(getattr(handler, "task_contract", None), "task_id", "") or "")


def _make_file_write_handler(config: AgentConfig):
    """创建 file_write 的 ToolHandler 适配器."""
    def _handler(
        args: Dict[str, Any],
        _response: Any,
        handler: Any,
    ) -> Generator[str, None, dict]:
        path = resolve_file_path(args.get("path", ""), config)
        mode = args.get("mode", "overwrite")
        action_str = {"prepend": "Prepending to", "append": "Appending to"}.get(mode, "Overwriting")
        yield f"[Action] {action_str} file: {os.path.basename(path)}\n"

        denial = write_denial(path, config)
        if denial:
            yield f"[Status] ERR {denial}\n"
            return StepOutcome(
                {"status": "error", "msg": denial},
                next_prompt="\n",
                action=StepAction.CONTINUE,
            )

        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            yield "[Status] ERR 失败: 缺少 content 参数\n"
            return {
                "status": "error",
                "msg": (
                    "file_write content argument is required and must be a "
                    "non-empty string. Native-only mode does not read reply-body "
                    "text, code fences, or <file_content> tags."
                ),
                "_za_next_prompt": "\n",
            }

        try:
            content = expand_file_refs(content, base_dir=config.workspace_dir)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            memory = _memory_writer(config, path)
            if memory is not None:
                def update(current: str | None) -> str:
                    if mode == "prepend":
                        return content + (current or "")
                    if mode == "append":
                        return (current or "") + content
                    if current:
                        raise ValueError("memory conflict: use file_read then file_patch, not overwrite")
                    return content

                memory.edit_from_tool(
                    Path(path).name, update, tool="file_write", task_id=_task_id(handler),
                )
            elif mode == "prepend":
                old = open(path, "r", encoding="utf-8").read() if os.path.exists(path) else ""
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content + old)
            else:
                fmode = "a" if mode == "append" else "w"
                with open(path, fmode, encoding="utf-8") as f:
                    f.write(content)
            _record_assistant_write(config, path, "file_write")
            yield f"[Status] OK {mode.capitalize()} 成功 ({len(content)} bytes)\n"
            return {"status": "success", "writed_bytes": len(content)}
        except Exception as e:
            yield f"[Status] ERR 写入异常: {str(e)}\n"
            return StepOutcome(
                {"status": "error", "msg": str(e)},
                next_prompt="\n",
                action=StepAction.CONTINUE,
            )
    return _handler


def _make_file_patch_handler(config: AgentConfig):
    """创建 file_patch 的 ToolHandler 适配器."""
    def _handler(
        args: Dict[str, Any],
        _response: Any,
        handler: Any,
    ) -> Generator[str, None, dict]:
        path = resolve_file_path(args.get("path", ""), config)
        yield f"[Action] Patching file: {path}\n"
        denial = write_denial(path, config)
        if denial:
            yield f"[Status] ERR {denial}\n"
            return StepOutcome(
                {"status": "error", "msg": denial},
                next_prompt="\n",
                action=StepAction.CONTINUE,
            )
        old_content = args.get("old_content", "")
        new_content = args.get("new_content", "")
        try:
            new_content = expand_file_refs(new_content, base_dir=config.workspace_dir)
        except ValueError as e:
            yield f"[Status] ERR 引用展开失败: {e}\n"
            return StepOutcome(
                {"status": "error", "msg": str(e)},
                next_prompt="\n",
                action=StepAction.CONTINUE,
            )
        try:
            memory = _memory_writer(config, path)
        except (OSError, ValueError) as exc:
            return {"status": "error", "msg": str(exc)}
        result = file_patch(path, old_content, new_content, memory=memory, task_id=_task_id(handler))
        if isinstance(result, dict) and result.get("status") == "success":
            _record_assistant_write(config, path, "file_patch")
        yield f"\n{str(result)}\n"
        return result
    return _handler
