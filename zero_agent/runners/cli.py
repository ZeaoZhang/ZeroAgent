"""CLI runner — ZeroAgent 交互式命令行入口.

提供 readline-based REPL、一次性任务模式和 reflect 反射式唤醒模式。
支持流式输出展示、/slash 命令、键盘中断处理。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time as _time
import uuid
from contextlib import contextmanager
from typing import Optional

from zero_agent.core import checkpoint as checkpoint_store
from zero_agent.core import hot_restart
from zero_agent.core.agent import ZeroAgent
from zero_agent.core.config import AgentConfig, default_config_path, load_default_config
from zero_agent.core.exceptions import ExtensionBootstrapError, LLMError
from zero_agent.core.types import TaskMode, TerminalEvent, TerminalStatus
from zero_agent.runners.agent_runner import _consume_agent_run
from zero_agent.runners import management
from zero_agent.utils.subagent_registry import (
    DEADLINE_ENV,
    EXIT_AFTER_ROUND_ENV,
    MANAGED_AGENT_ID_ENV,
    MANAGED_GROUP_ENV,
    MANAGED_TASK_EXITS,
    OWNER_CHAIN_ENV,
    PARENT_AGENT_ID_ENV,
    REGISTRY_ENV,
    SESSION_ID_ENV,
    STRICT_FUNC_ENV,
    WorkerLifetime,
    append_subagent_event,
    report_worker_result,
    subagent_record,
    supervise_cli_worker,
    take_subagent_cancel,
)
from zero_agent.utils.upgrade import pinned_module_argv, reconcile_active_launcher


_SUPERVISOR_ENV = "ZERO_AGENT_CLI_SUPERVISOR"


_ERROR_TERMINAL_STATUSES = {
    TerminalStatus.FAILED,
    TerminalStatus.PROTOCOL_ERROR,
    TerminalStatus.BUDGET_EXHAUSTED,
}


def _waiting_terminal_text(terminal: TerminalEvent) -> str:
    payload = terminal.data if isinstance(terminal.data, dict) else {}
    nested = payload.get("data")
    if isinstance(nested, dict):
        payload = nested
    fallback = terminal.text or terminal.reason or "Waiting for user input"
    question = str(payload.get("question") or fallback)
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return question
    options = "\n".join(f"- {candidate}" for candidate in candidates)
    return f"{question}\n\n{options}"


def _terminal_message(terminal: TerminalEvent) -> str:
    if terminal.status == TerminalStatus.WAITING:
        return _waiting_terminal_text(terminal)
    if terminal.status == TerminalStatus.CANCELLED:
        return terminal.reason or "Cancelled"
    if terminal.status == TerminalStatus.BUDGET_EXHAUSTED:
        if terminal.text:
            return terminal.text
        suffix = f" ({terminal.reason})" if terminal.reason else ""
        return f"Reached the turn/retry budget; task not completed{suffix}"
    if terminal.status in _ERROR_TERMINAL_STATUSES:
        return terminal.text or terminal.reason or terminal.status.value
    return ""


def _display_terminal(terminal: TerminalEvent) -> None:
    message = _terminal_message(terminal)
    if not message:
        return
    label = "Waiting" if terminal.status == TerminalStatus.WAITING else terminal.status.value
    stream = sys.stderr if terminal.status in _ERROR_TERMINAL_STATUSES else sys.stdout
    print(f"\n[{label}] {message}", file=stream)


def _consume_prompt(
    agent: ZeroAgent,
    prompt: str,
    on_chunk,
    *,
    initial_mode: TaskMode = TaskMode.OPEN,
    plan_path: Optional[str] = None,
    expected_artifacts: tuple[str, ...] = (),
    project_id: str = "",
    task_kind: str = "",
    cancel_event: threading.Event | None = None,
) -> TerminalEvent:
    try:
        options = {key: value for key, value in (
            ("expected_artifacts", expected_artifacts), ("project_id", project_id), ("task_kind", task_kind),
        ) if value}
        gen = agent.run(prompt, initial_mode=initial_mode, plan_path=plan_path, **options)
    except Exception as exc:
        return TerminalEvent(
            status=TerminalStatus.FAILED,
            reason=type(exc).__name__,
            text=str(exc),
        )
    return _consume_agent_run(gen, on_chunk, cancel_event=cancel_event)


def _write_task_mode_evidence(agent: ZeroAgent, io_dir: str) -> None:
    """Write the current task evidence ledger for plan verifier handoff."""

    handler = getattr(agent, "handler", None)
    ledger = getattr(handler, "evidence_ledger", None)
    contract = getattr(handler, "task_contract", None)
    if ledger is None or contract is None:
        return
    try:
        from zero_agent.core.completion import write_evidence_json

        task_id = str(getattr(contract, "task_id", "") or "")
        if not task_id:
            return
        write_evidence_json(os.path.join(io_dir, "evidence.json"), task_id, ledger)
    except Exception:
        return


def main(argv: Optional[list[str]] = None) -> None:
    """CLI 主入口.

    Args:
        argv: 命令行参数列表，None 时使用 sys.argv[1:].
    """
    reconcile_active_launcher()
    if management.dispatch(sys.argv[1:] if argv is None else argv):
        return
    parser = _build_parser()
    args = parser.parse_args(argv)
    if (args.output_file or args.project_id or args.task_kind) and (
        not args.input or args.task or args.func or args.reflect
    ):
        parser.error("--output-file, --project-id and --task-kind require a one-shot -i request")

    # 热重启是 exec 同一进程：保留原会话 ID；新进程分配独立 ID。
    if not os.environ.get("ZA_RESUME_CHECKPOINT"):
        os.environ["ZA_AGENT_SESSION_ID"] = f"cli-{uuid.uuid4().hex[:12]}"

    functional_mode = args.func or args.task
    if functional_mode:
        supervisor = os.environ.pop(_SUPERVISOR_ENV, "")
        io_dir = os.path.abspath(os.path.expanduser(functional_mode))
        output_path = ""
        if args.func:
            output_path = os.path.splitext(io_dir)[0] + ".out.txt"
            io_dir = os.path.dirname(io_dir)
        worker_args = list(sys.argv[1:] if argv is None else argv)
        if supervisor:
            def pid_ready(pid):
                print(pid, flush=True)
                sys.stdout.close()

            background = supervisor == "background"
            stderr = None
            if background and args.task:
                try:
                    os.makedirs(io_dir, exist_ok=True)
                    stderr = open(os.path.join(io_dir, "stderr.log"), "ab")
                except OSError:
                    pass
            try:
                raise SystemExit(supervise_cli_worker(
                    worker_args, io_dir, output_path=output_path,
                    pid_ready=pid_ready if background else None,
                    stdout=subprocess.DEVNULL if background else None,
                    name=os.path.basename(args.func) if args.func else "",
                    stderr=(stderr or subprocess.DEVNULL) if background else None,
                ))
            finally:
                if stderr is not None:
                    stderr.close()
        if not os.environ.get(MANAGED_AGENT_ID_ENV) and (
            not args.nobg or any(os.environ.get(key) for key in (REGISTRY_ENV, OWNER_CHAIN_ENV, DEADLINE_ENV))
        ):
            background = not args.nobg
            child_env = os.environ.copy()
            child_env[_SUPERVISOR_ENV] = "background" if background else "foreground"
            if background:
                for key in ("ZA_RESUME_CHECKPOINT", "ZA_AGENT_SESSION_ID", "ZA_HOT_RESTART"):
                    child_env.pop(key, None)
                worker_args.append("--nobg")
            lifetime = None
            try:
                if not background:
                    lifetime = WorkerLifetime()
                    lifetime.extend(child_env)
                proc = subprocess.Popen(
                    pinned_module_argv("zero_agent.runners.cli", *worker_args),
                    stdin=subprocess.DEVNULL if background else None,
                    stdout=subprocess.PIPE if background else None,
                    stderr=subprocess.DEVNULL if background else None,
                    start_new_session=os.name == "posix",
                    env=child_env, text=True,
                )
                if background:
                    with proc.stdout:
                        pid = proc.stdout.readline().strip()
                    if not pid:
                        print("[Error] Could not start the background worker.", file=sys.stderr)
                        raise SystemExit(proc.wait() or 1)
                    print(f"PID: {pid}")
                    raise SystemExit(0)
                try:
                    raise SystemExit(proc.wait())
                except KeyboardInterrupt:
                    lifetime.close()
                    proc.wait(timeout=2)
                    raise SystemExit(1) from None
            finally:
                if lifetime is not None:
                    lifetime.close()

    # 构建配置
    config = _load_config(args)
    if args.nolog:
        config.log_dir = None
    config._checkpoint_session_id = os.environ["ZA_AGENT_SESSION_ID"]
    config._checkpoint_source = "cli"

    # 创建 agent
    try:
        agent = ZeroAgent(config=config)
    except ExtensionBootstrapError as exc:
        print(
            f"ZeroAgent 启动失败：{exc}\n"
            "为避免在无写入保护的情况下运行，进程已终止。",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    agent.handler.max_turns = agent.config.max_turns

    # --no-user-tools: 从运行时注册表中移除 ask_user 和 long_term_update
    if args.no_user_tools:
        agent.registry.remove("ask_user")
        agent.registry.remove("start_long_term_update")

    # 记录配置路径以支持热重载
    agent.set_config_path(getattr(config, "_source_path", None))
    agent.set_hot_restart_hook(lambda reason: _cli_hot_restart(agent, reason))
    resume_prompt, waiting_question = _restore_restart_checkpoint(agent)
    if waiting_question:
        print(f"\n[Waiting] {waiting_question}")

    if waiting_question and not resume_prompt and not (
        args.reflect is None and args.func is None and args.task is None
        and args.input is None
    ):
        # 非交互模式没有答复入口：打印待答问题后退出，避免盲目重跑。
        agent.close()
        return

    try:
        if args.reflect:
            # Reflect 反射模式
            if args.llm_no is not None:
                agent.next_llm(args.llm_no)
            _run_reflect(
                agent,
                args.reflect,
                _parse_reflect_args(args.reflect_arg),
                resume_prompt=resume_prompt,
            )
        elif args.func:
            if args.llm_no is not None:
                agent.next_llm(args.llm_no)
            _run_func_mode(agent, args.func, args.history, resume_prompt=resume_prompt)
        elif args.task:
            if args.llm_no is not None:
                agent.next_llm(args.llm_no)
            _run_task_mode(agent, args.task, args.history, resume_prompt=resume_prompt)
        elif args.input:
            # 一次性任务模式
            _run_oneshot(agent, resume_prompt or args.input, expected_artifacts=tuple(args.output_file),
                         project_id=args.project_id, task_kind=args.task_kind)
        else:
            # 交互 REPL 模式
            _run_repl(
                agent,
                resume_prompt=resume_prompt,
                waiting_question=waiting_question,
            )
    finally:
        # 退出前释放扩展（MCP 子进程）；幂等，atexit 还会兜底一次
        agent.close()


def _build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器.

    Returns:
        配置好的 ArgumentParser.
    """
    parser = argparse.ArgumentParser(
        prog="zero-agent",
        description="ZeroAgent — 干净可复用的自主 Agent 框架",
        epilog=management.COMMAND_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config",
        default=None,
        help="YAML 配置文件路径",
    )
    parser.add_argument(
        "-i", "--input",
        default=None,
        help="一次性任务输入（非交互模式）",
    )
    parser.add_argument("--output-file", action="append", default=[], metavar="PATH",
                        help="Require a new or updated deliverable at PATH for -i (repeatable)")
    parser.add_argument("--project-id", default="", help="Project scope for a one-shot task")
    parser.add_argument("--task-kind", default="", help="Preference scope, e.g. weekly_report")
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        default=None,
        help="详细输出模式",
    )
    parser.add_argument(
        "-q", "--quiet",
        action="store_true",
        default=None,
        help="安静模式（非详细输出）",
    )
    parser.add_argument(
        "-m", "--model",
        default=None,
        help="覆盖配置中的模型 ID",
    )
    parser.add_argument(
        "--llm-no",
        "--llm_no",
        dest="llm_no",
        type=int,
        default=None,
        help="按配置顺序选择第 N 个 LLM 后端（从 0 开始）",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=None,
        help="最大轮次限制（默认使用 YAML 配置值）",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="覆盖工作目录",
    )
    parser.add_argument(
        "-r", "--reflect",
        default=None,
        help="Reflect 反射模式: 指定 reflect 模块文件路径",
    )
    parser.add_argument(
        "--reflect-arg",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="传递给 reflect 模块 init() 的参数，可重复指定",
    )
    parser.add_argument(
        "--task",
        default=None,
        help="文件 I/O 批量模式: 从 IODIR/input.txt 读取任务，输出到 IODIR/",
    )
    parser.add_argument(
        "--func",
        default=None,
        help="纯函数模式: 读取 PROMPT_FILE，执行一次 agent 任务，输出 <stem>.out.txt",
    )
    parser.add_argument(
        "--permission-mode",
        choices=("ask", "full"),
        default=None,
        help="工具门控模式：ask 需要审批，full 绕过全部扩展门控",
    )
    parser.add_argument(
        "--nobg",
        action="store_true",
        default=False,
        help="前台运行 --func/--task（不使用子进程后台化）",
    )
    parser.add_argument(
        "--history",
        default=None,
        help="对话历史 JSON 文件路径（用于 --func/--task 恢复历史）",
    )
    parser.add_argument(
        "--nolog",
        action="store_true",
        default=False,
        help="禁用 LLM 响应日志记录",
    )
    parser.add_argument(
        "--no-user-tools",
        action="store_true",
        default=False,
        help="移除 ask_user 和 start_long_term_update 工具",
    )
    return parser


def _load_config(args: argparse.Namespace) -> AgentConfig:
    """从命令行参数加载配置.

    优先级: YAML 文件 > 环境变量.
    命令行参数（model, workspace, verbose）可覆盖 YAML 中的值.

    Args:
        args: 解析后的命令行参数.

    Returns:
        AgentConfig 实例.
    """
    config_path = args.config or str(default_config_path())
    if args.config:
        config = AgentConfig.from_yaml(config_path)
    else:
        config = load_default_config()

    from zero_agent.utils.session_paths import set_sessions_dir
    set_sessions_dir(os.path.abspath(config.sessions_dir))

    # 命令行覆盖
    if args.model:
        for backend in config.llm_backends.values():
            backend.model = args.model
    if args.workspace:
        config.workspace_dir = args.workspace
    if args.max_turns is not None:
        config.max_turns = args.max_turns
    if getattr(args, "permission_mode", None):
        config.permission_mode = args.permission_mode
    if args.verbose:
        config.verbose = True
    elif args.quiet:
        config.verbose = False

    config._source_path = config_path  # type: ignore[attr-defined]
    return config


def _restore_restart_checkpoint(
    agent: ZeroAgent,
) -> tuple[Optional[str], Optional[str]]:
    """Restore the checkpoint referenced by ``ZA_RESUME_CHECKPOINT``.

    Returns:
        ``(resume_prompt, waiting_question)``; both None when there is nothing
        to resume.
    """
    path = os.environ.pop("ZA_RESUME_CHECKPOINT", "")
    if not path:
        return None, None
    data = checkpoint_store.load(path)
    if not data:
        return None, None
    if checkpoint_store.restart_budget_exhausted(data):
        print(
            f"\n[hot-restart] {int(checkpoint_store.RESTART_BUDGET_WINDOW // 60)} "
            f"分钟内已热重启 {checkpoint_store.RESTART_BUDGET_LIMIT} 次，"
            "疑似重启循环；已停止自动续跑，请检查核心代码后手动重试。",
            file=sys.stderr,
        )
        agent.clear_checkpoint()
        return None, None
    if not agent.restore_checkpoint(data):
        return None, None
    pending = agent.pending_task_state
    if (
        data.get("status") == "waiting"
        and pending is not None
        and pending.waiting_kind != "restart"
    ):
        return None, pending.waiting_prompt()[0]
    return agent.take_restart_prompt(), None


def _cli_hot_restart(agent: ZeroAgent, reason: str) -> None:
    """Save a checkpoint and exec a fresh interpreter for the same task."""

    path = ""
    if agent.restart_checkpoint_armed and agent.last_checkpoint_path:
        path = str(agent.last_checkpoint_path)
    if not path:
        saved = agent.save_checkpoint(status="running", restart=True)
        path = str(saved) if saved is not None else ""
    if path:
        os.environ["ZA_RESUME_CHECKPOINT"] = path
    else:
        os.environ.pop("ZA_RESUME_CHECKPOINT", None)
    os.environ["ZA_HOT_RESTART"] = "1"
    agent.close()
    if path:
        print("\n[hot-restart] 核心代码已变化，正在热重启并自动续跑…", file=sys.stderr)
    else:
        print(
            "\n[hot-restart] 核心代码已变化，正在热重启"
            "（当前没有运行中任务，不恢复对话）…",
            file=sys.stderr,
        )
    try:
        hot_restart.restart_process()
    except Exception as exc:  # noqa: BLE001 - exec 失败必须给出可操作信息
        print(f"[hot-restart] 重启失败: {exc}", file=sys.stderr)
        raise SystemExit(75) from exc


def _run_oneshot(agent: ZeroAgent, task: str, *, expected_artifacts: tuple[str, ...] = (),
                 project_id: str = "", task_kind: str = "") -> None:
    """一次性任务模式：执行单个任务并退出."""
    try:
        terminal = _consume_prompt(agent, task, _display_chunk, expected_artifacts=expected_artifacts,
                                   project_id=project_id, task_kind=task_kind)
    except KeyboardInterrupt:
        agent.abort()
        print("\n[Interrupted]")
        return
    _display_terminal(terminal)
    if terminal.status in _ERROR_TERMINAL_STATUSES:
        sys.exit(1)


def _run_repl(
    agent: ZeroAgent,
    *,
    resume_prompt: Optional[str] = None,
    waiting_question: Optional[str] = None,
) -> None:
    """交互 REPL 模式：循环读取用户输入并执行.

    Args:
        agent: ZeroAgent 实例.
        resume_prompt: 热重启后的自动续跑提示.
        waiting_question: 恢复出的待答问题（下一次输入即答复）.
    """
    # 启用 readline 以支持历史记录和行编辑
    _setup_readline()

    _print_welcome(agent)

    if resume_prompt:
        try:
            terminal = _consume_prompt(agent, resume_prompt, _display_chunk)
            _display_terminal(terminal)
        except KeyboardInterrupt:
            agent.abort()
            print("\n[Interrupted]")
    elif waiting_question:
        print(f"\n[Waiting] {waiting_question}\n")

    while True:
        try:
            user_input = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            break

        if not user_input:
            continue

        # /slash 命令
        if user_input.startswith("/"):
            if _handle_slash_cmd(user_input, agent):
                break
            continue
        try:
            terminal = _consume_prompt(agent, user_input, _display_chunk)
        except KeyboardInterrupt:
            agent.abort()
            print("\n[Interrupted]")
            continue
        _display_terminal(terminal)


def _setup_readline() -> None:
    """配置 readline 历史持久化."""
    try:
        import readline

        history_file = os.path.join(
            os.path.expanduser("~"), ".zero_agent", "history"
        )
        os.makedirs(os.path.dirname(history_file), exist_ok=True)

        try:
            readline.read_history_file(history_file)
        except FileNotFoundError:
            pass

        import atexit
        atexit.register(lambda: readline.write_history_file(history_file))
    except ImportError:
        pass


def _display_chunk(chunk: object) -> None:
    """在终端展示一个 chunk.

    字符串直接输出，dict 中的 turn 信息格式化输出.

    Args:
        chunk: AgentLoop yield 的数据块.
    """
    if isinstance(chunk, dict):
        if "turn" in chunk:
            return  # turn 号不单独打印，下一行有 LLM Running 标题
    elif isinstance(chunk, str):
        sys.stdout.write(chunk)
        sys.stdout.flush()


def _build_resume_prompt(agent: ZeroAgent) -> str:
    """扫描工作目录生成恢复历史会话的 prompt.

    Args:
        agent: ZeroAgent 实例.

    Returns:
        格式化的恢复提示字符串.
    """
    import os

    lines: list[str] = []
    ws = agent.config.workspace_dir
    log_dir = getattr(agent.config, "log_dir", None)

    # 扫描日志目录
    if log_dir and os.path.isdir(log_dir):
        logs = sorted(
            [f for f in os.listdir(log_dir) if f.endswith(".log")],
            key=lambda f: os.path.getmtime(os.path.join(log_dir, f)),
            reverse=True,
        )
        if logs:
            lines.append("最近的会话日志:")
            for log in logs[:5]:
                log_path = os.path.join(log_dir, log)
                size = os.path.getsize(log_path)
                mtime = os.path.getmtime(log_path)
                import datetime
                dt = datetime.datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M")
                lines.append(f"  {log} ({size}b, {dt})")

    # 扫描记忆文件
    memory_dir = agent.config.memory_dir
    if os.path.isdir(memory_dir):
        mem_files = [
            f for f in os.listdir(memory_dir)
            if os.path.isfile(os.path.join(memory_dir, f))
        ]
        if mem_files:
            lines.append("\n记忆文件:")
            for mf in sorted(mem_files)[:10]:
                lines.append(f"  {mf}")

    if lines:
        lines.insert(0, "=== 会话恢复信息 ===\n")
        lines.append(
            "\n可使用 [SYSTEM] Continue from previous session... "
            "开始恢复会话，先用 file_read 查看记忆文件中上次任务的上下文。"
        )
    else:
        lines.append("未找到可恢复的会话记录。")

    return "\n".join(lines)


_PLAN_USAGE = (
    "  用法:\n"
    "    /plan <task>      创建计划工作区并进入 plan 模式\n"
    "    /plan execute     执行已就绪的计划\n"
)


def _is_plan_command(cmd: str) -> bool:
    """Return True when *cmd* is a ``/plan`` command."""
    stripped = cmd.strip()
    parts = stripped[1:].split(maxsplit=1) if stripped.startswith("/") else []
    return bool(parts) and parts[0].lower() == "plan"


def _agent_owns_plan(agent: ZeroAgent, plan_path: str) -> bool:
    """Return True when the agent's current contract references *plan_path*."""
    handler = getattr(agent, "handler", None)
    contract = getattr(handler, "task_contract", None)
    return bool(contract and getattr(contract, "plan_path", None) == plan_path)


def _handle_plan_slash(cmd: str, agent: ZeroAgent) -> None:
    """Handle ``/plan <task>`` and ``/plan execute`` for the REPL."""
    from zero_agent.frontends.commands.slash_commands import (
        has_active_plan,
        resolve_pending_plan,
        resolve_ready_plan,
    )
    from zero_agent.frontends.plan_command import create_plan_workspace

    rest = cmd.strip()[1:]
    parts = rest.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    if not arg:
        print(_PLAN_USAGE)
        return

    if getattr(agent, "_is_running_task", False):
        print("  当前有任务正在运行，请先等待完成后再执行 /plan")
        return

    if arg.lower() == "execute":
        pending = resolve_pending_plan(agent)
        if pending is not None:
            task, mode, plan_path = pending
        else:
            ready = resolve_ready_plan(agent)
            if ready is None:
                print("  没有就绪的计划可执行（先 /plan <task> 完成规划）")
                return
            task, plan_path = ready
            mode = TaskMode.EXECUTING
        terminal = _consume_prompt(
            agent,
            task,
            _display_chunk,
            initial_mode=mode,
            plan_path=plan_path,
        )
        _display_terminal(terminal)
        return

    if has_active_plan(agent):
        print("  已存在活动计划，请先 /plan execute 完成后再创建新计划")
        return

    workspace = create_plan_workspace(agent.config.workspace_dir, arg)
    terminal = _consume_prompt(
        agent,
        arg,
        _display_chunk,
        initial_mode=TaskMode.PLAN,
        plan_path=workspace.path,
    )
    # A startup failure means the agent never adopted this workspace; clean up
    # only the directory this call created.
    if (
        terminal.status in _ERROR_TERMINAL_STATUSES
        and not _agent_owns_plan(agent, workspace.path)
    ):
        shutil.rmtree(workspace.directory, ignore_errors=True)
    _display_terminal(terminal)


def _handle_slash_cmd(cmd: str, agent: ZeroAgent) -> bool:
    """处理 /slash 命令.

    Args:
        cmd: 用户输入的原始命令.
        agent: ZeroAgent 实例.

    Returns:
        True 表示需要退出 REPL.
    """
    from zero_agent.frontends.commands import handle_command, is_exit_command

    if is_exit_command(cmd):
        print("Bye.")
        return True

    if _is_plan_command(cmd):
        _handle_plan_slash(cmd, agent)
        return False

    try:
        result = handle_command(cmd, agent)
    except ImportError as e:
        # Fall back to legacy handler if new system not available
        print(f"  [WARN] Command system unavailable: {e}")
        return _handle_slash_cmd_legacy(cmd, agent)

    if result:
        print(result)
    return False


def _handle_slash_cmd_legacy(cmd: str, agent: ZeroAgent) -> bool:
    """旧的 /slash 命令处理器的后备.

    在新的命令系统不可用时使用。
    保留原有逻辑以保持兼容性。.
    """
    parts = cmd.split()
    action = parts[0].lower()

    if action in ("/exit", "/quit", "/q"):
        print("Bye.")
        return True
    elif action == "/tools":
        for tool in agent.registry.list_all():
            print(f"  {tool.name} — {tool.description[:80]}")
    elif action.startswith("/session."):
        # /session.xxx=yyy 动态设置当前 session 属性
        if "=" in action:
            import json
            attr_path, value = action[1:].split("=", 1)
            attr_path = attr_path.strip()
            value = value.strip()
            try:
                parsed_value = json.loads(value)
            except (json.JSONDecodeError, ValueError):
                parsed_value = value
            try:
                parts_attr = attr_path.split(".")
                target = agent.client
                for seg in parts_attr[1:]:
                    target = getattr(target, seg) if hasattr(target, seg) else target
                if hasattr(target, "__setattr__"):
                    setattr(target, parts_attr[-1] if len(parts_attr) > 1 else "session", parsed_value)
                print(f"  {attr_path} = {parsed_value}")
            except Exception as e:
                print(f"  设置失败: {e}")
        else:
            print("  用法: /session.<属性>=<值>  例如 /session.max_tokens=8192")
    elif action == "/resume":
        resume_prompt = _build_resume_prompt(agent)
        print(resume_prompt)
    elif action == "/new":
        _new_session(agent)
    else:
        print(f"  未知命令: {action}（/help 查看帮助）")
    return False


def _save_snapshot(agent: ZeroAgent) -> None:
    """保存当前会话快照为 JSON 文件.

    Args:
        agent: ZeroAgent 实例.
    """
    import datetime

    snapshot_dir = os.path.join(
        os.path.expanduser("~"), ".zero_agent", "snapshots"
    )
    os.makedirs(snapshot_dir, exist_ok=True)

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    snapshot_path = os.path.join(snapshot_dir, f"session_{timestamp}.json")

    snapshot = {
        "timestamp": timestamp,
        "system": getattr(agent.client, "system", ""),
        "history": getattr(agent.client, "history", []),
        "model": getattr(agent.client, "name", "unknown"),
    }

    with open(snapshot_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    print(f"  会话快照已保存: {snapshot_path}")


def _new_session(agent: ZeroAgent) -> None:
    """开始新会话：清除历史记录，保留后端配置.

    Args:
        agent: ZeroAgent 实例.
    """
    agent.client.history = []
    agent.client.system = ""
    agent.handler.working = {}
    agent.handler.history_info = []
    agent.handler._empty_ct = 0
    agent.clear_pending_task()
    agent.clear_checkpoint()
    print("  新会话已开始（后端配置保留）")


def _start_subagent_tracking(agent: ZeroAgent, io_dir: str, *, name: str = "", output_path: str = "") -> Optional[dict]:
    """Publish this CLI task to its parent desktop session, when present."""
    registry_path = os.environ.get(REGISTRY_ENV, "").strip()
    session_id = os.environ.get(SESSION_ID_ENV, "").strip()
    managed_id = os.environ.get(MANAGED_AGENT_ID_ENV, "")
    if not managed_id and (not registry_path or not session_id):
        return None

    record = subagent_record(
        managed_id or f"subagent-{uuid.uuid4().hex}",
        os.environ.get(PARENT_AGENT_ID_ENV, "").strip(),
        io_dir,
        os.getpid(),
        os.name == "posix" and os.getpid() == os.getpgrp(),
        name=name,
        output_path=output_path,
    )
    record["cancel_supported"] = True
    if managed_id:
        record["managed"] = True
    # The manager validates the delivery and publishes the only event stream
    # for its worker, including startup failure and timeout.
    if not managed_id and not append_subagent_event(registry_path, record):
        return None

    config = getattr(agent, "config", None)
    if config is not None:
        config._desktop_subagent_registry_path = registry_path
        config._desktop_session_id = session_id
        config._desktop_agent_id = record["id"]
    return record


def _finish_subagent_tracking(record: Optional[dict], status: str, reason: str = "") -> None:
    if record is None:
        return
    record.update(status=status, updated_at=_time.time(), reason=reason, terminal=True)
    if record.get("managed"):
        report_worker_result(status, reason, terminal=True)
    else:
        append_subagent_event(os.environ.get(REGISTRY_ENV, ""), dict(record))


def _set_subagent_tracking_status(
    record: Optional[dict],
    status: str,
    reason: str = "",
) -> None:
    if record is None:
        return
    record.update({"status": status, "updated_at": _time.time(), "reason": reason})
    if record.get("managed"):
        report_worker_result(status, reason, terminal=False)
    else:
        append_subagent_event(os.environ.get(REGISTRY_ENV, ""), dict(record))


def _run_task_mode(
    agent: ZeroAgent,
    io_dir: str,
    history_file: Optional[str] = None,
    resume_prompt: Optional[str] = None,
) -> None:
    """Run one task and report start/finish to a parent desktop session."""
    with _tracked_subagent(agent, io_dir) as (record, cancel_event):
        _run_task_mode_impl(
            agent,
            io_dir,
            history_file,
            record,
            resume_prompt=resume_prompt,
            cancel_event=cancel_event,
        )


@contextmanager
def _tracked_subagent(agent: ZeroAgent, io_dir: str, *, name: str = "", output_path: str = ""):
    record = _start_subagent_tracking(agent, io_dir, name=name, output_path=output_path)
    self_reporting = record is not None and not record.get("managed")
    cancel_event = threading.Event() if self_reporting else None
    stop_watcher = threading.Event()
    watcher = None
    if self_reporting:
        def watch_cancel(registry_path, agent_id):
            while not stop_watcher.wait(0.1):
                if take_subagent_cancel(registry_path, agent_id):
                    cancel_event.set()
                    agent.abort()
                    return

        watcher = threading.Thread(
            target=watch_cancel, args=(os.environ[REGISTRY_ENV], record["id"]),
            daemon=True,
        )
        watcher.start()

    previous_sigterm = None
    if (os.environ.get(MANAGED_GROUP_ENV) == "1"
            and threading.current_thread() is threading.main_thread()):
        # Unwind active tool generators before the outer owner escalates.
        def interrupt(_signum, _frame):
            raise KeyboardInterrupt

        previous_sigterm = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield record, cancel_event
    except SystemExit as exc:
        if record and record.get("terminal"):
            raise
        code = exc.code
        if code in (None, 0):
            reason = str(record.get("reason") or "") if record else ""
            _finish_subagent_tracking(record, "completed", reason)
        else:
            _finish_subagent_tracking(record, "failed", str(code))
        raise
    except BaseException as exc:
        if not record or not record.get("terminal"):
            if isinstance(exc, KeyboardInterrupt):
                _finish_subagent_tracking(record, "cancelled", "keyboard_interrupt")
            else:
                _finish_subagent_tracking(record, "failed", f"{type(exc).__name__}: {exc}")
        raise
    else:
        if not record or not record.get("terminal"):
            _finish_subagent_tracking(record, "completed")
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        stop_watcher.set()
        if watcher is not None:
            watcher.join()
            take_subagent_cancel(os.environ[REGISTRY_ENV], record["id"])


def _run_task_mode_impl(
    agent: ZeroAgent,
    io_dir: str,
    history_file: Optional[str] = None,
    subagent_record: Optional[dict] = None,
    resume_prompt: Optional[str] = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """文件 I/O 批量模式：GA 兼容的持续子 agent 协作.

    输入发现顺序: input.txt 优先, 回退 input.md (兼容旧调用方).
    输出文件名: 第一轮 output.txt; 后续 output1.txt, output2.txt, ...
    兼容性: 第一轮同时写入 output.md (副本).
    每轮结束后追加 [ROUND END] 标记, 然后等待 reply.txt 进入下一轮.

    Args:
        agent: ZeroAgent 实例.
        io_dir: I/O 目录路径.
        history_file: 可选的对话历史 JSON 文件路径.
    """
    import os
    import json as _json
    from zero_agent.utils.files import consume_file

    if resume_prompt:
        # 检查点已恢复 history / handler；不要再用 --history 或 input.txt 覆盖
        raw = resume_prompt
        round_value = int(agent.checkpoint_context.get("round", 0) or 0)
        nround: int | str = "" if round_value == 0 else round_value
        print(f"[Task Mode] 热重启续跑（round={round_value}）")
    else:
        # 加载历史
        if history_file and os.path.isfile(history_file):
            with open(history_file, encoding="utf-8") as f:
                agent.client.history = _json.loads(f.read())

        # 输入发现: input.txt 优先, 回退 input.md
        input_txt = os.path.join(io_dir, "input.txt")
        input_md = os.path.join(io_dir, "input.md")
        if os.path.isfile(input_txt):
            input_path = input_txt
        elif os.path.isfile(input_md):
            input_path = input_md
        else:
            print(f"[Error] 输入文件不存在: {input_txt} 或 {input_md}")
            sys.exit(1)

        with open(input_path, encoding="utf-8") as f:
            raw = f.read().strip()

        if not raw:
            print("[Error] 输入文件为空")
            sys.exit(1)

        nround = ""
        print(f"[Task Mode] 读取任务: {input_path}")
    # 设置 task_dir 为 io_dir 以启用文件干预 (_keyinfo/_intervene/_stop)
    agent.task_dir = io_dir

    print(f"[Task Mode] 任务: {raw[:100]}...")

    failed = False
    while True:
        if isinstance(nround, int):
            outfile = os.path.join(io_dir, f"output{nround}.txt")
        else:
            outfile = os.path.join(io_dir, "output.txt")

        agent.checkpoint_context = {
            "mode": "task",
            "io_dir": io_dir,
            "round": nround if isinstance(nround, int) else 0,
        }

        output_lines: list[str] = []

        def on_chunk(chunk: object) -> None:
            _display_chunk(chunk)
            if isinstance(chunk, str):
                output_lines.append(chunk)

        try:
            terminal = _consume_prompt(agent, raw, on_chunk, cancel_event=cancel_event)
        except KeyboardInterrupt:
            agent.abort()
            output_lines.append("\n[Interrupted]")
            with open(outfile, "w", encoding="utf-8") as f:
                f.write("".join(output_lines) + "\n\n[ROUND END]\n")
            sys.exit(1)

        _write_task_mode_evidence(agent, io_dir)
        terminal_message = _terminal_message(terminal)
        if terminal_message and terminal.status != TerminalStatus.COMPLETED:
            output_lines.append(
                f"\n[{terminal.status.value}] {terminal_message}\n"
            )
        failed = terminal.status in _ERROR_TERMINAL_STATUSES
        # 写入输出 + [ROUND END]
        with open(outfile, "w", encoding="utf-8") as f:
            f.write("".join(output_lines) + "\n\n[ROUND END]\n")
        print(f"\n[Task Mode] 输出已写入: {outfile}")

        # 第一轮兼容: 写 output.md 副本
        if not isinstance(nround, int):
            output_md = os.path.join(io_dir, "output.md")
            with open(output_md, "w", encoding="utf-8") as f:
                f.write("".join(output_lines) + "\n\n[ROUND END]\n")

        # A managed single-round task has no reply loop. Partial text is
        # not a delivery, even when the ordinary interactive mode exits 0.
        if os.environ.get(MANAGED_AGENT_ID_ENV) and (
            terminal.status != TerminalStatus.WAITING or os.environ.get(EXIT_AFTER_ROUND_ENV) == "1"
        ):
            exit_code = MANAGED_TASK_EXITS.get(terminal.status.value)
            if exit_code is not None:
                _finish_subagent_tracking(subagent_record, terminal.status.value, terminal.reason)
                sys.exit(exit_code)
        if cancel_event is not None and cancel_event.is_set():
            _finish_subagent_tracking(subagent_record, "cancelled", "user_cancelled")
            return
        if failed:
            _finish_subagent_tracking(subagent_record, terminal.status.value, terminal.reason)
            sys.exit(1)

        # 消费 stale _stop (已经成功停下来了, 避免打断下次 reply)
        consume_file(io_dir, "_stop")

        if os.environ.get(EXIT_AFTER_ROUND_ENV) == "1":
            return

        # 等待 reply.txt, 最多 600 秒 (300 x 2s)
        _set_subagent_tracking_status(subagent_record, "waiting")
        reply = None
        for _ in range(300):
            if cancel_event is None:
                _time.sleep(2)
            elif cancel_event.wait(2):
                _finish_subagent_tracking(subagent_record, "cancelled", "user_cancelled")
                return
            reply = consume_file(io_dir, "reply.txt")
            if reply:
                break
        else:
            # 超时退出
            if subagent_record is not None:
                subagent_record["reason"] = "reply_timeout"
            sys.exit(0)

        if not reply:
            if subagent_record is not None:
                subagent_record["reason"] = "reply_timeout"
            sys.exit(0)

        # 用 reply 内容作为下一轮任务
        _set_subagent_tracking_status(subagent_record, "running")
        raw = reply
        nround = 1 if not isinstance(nround, int) else nround + 1


def _run_func_mode(
    agent: ZeroAgent,
    prompt_file: str,
    history_file: Optional[str] = None,
    resume_prompt: Optional[str] = None,
) -> None:
    """纯函数模式: 读取 PROMPT_FILE, 运行一次 agent 任务, 写 <stem>.out.txt.

    Args:
        agent: ZeroAgent 实例.
        prompt_file: 提示词文件路径.
        history_file: 可选的对话历史 JSON 文件路径.
        resume_prompt: 热重启后的续跑提示（跳过文件与历史读取）.
    """
    out_path = os.path.splitext(prompt_file)[0] + ".out.txt"
    if resume_prompt:
        out_path = str(agent.checkpoint_context.get("out_path") or out_path)
    with _tracked_subagent(
        agent, os.path.dirname(prompt_file), name=os.path.basename(prompt_file), output_path=out_path,
    ) as (record, cancel_event):
        terminal = _run_func_mode_impl(
            agent, prompt_file, history_file, resume_prompt, out_path, cancel_event,
        )
        _finish_subagent_tracking(record, terminal.status.value, terminal.reason)
    if os.environ.get(STRICT_FUNC_ENV) == "1" and terminal.status != TerminalStatus.COMPLETED:
        sys.exit(MANAGED_TASK_EXITS.get(terminal.status.value, 1))
    if terminal.status in _ERROR_TERMINAL_STATUSES or terminal.reason == "keyboard_interrupt":
        sys.exit(1)


def _run_func_mode_impl(
    agent, prompt_file, history_file, resume_prompt, out_path, cancel_event=None,
) -> TerminalEvent:
    import os
    import json as _json

    if resume_prompt:
        prompt = resume_prompt
    else:
        # 加载历史
        if history_file and os.path.isfile(history_file):
            with open(history_file, encoding="utf-8") as f:
                agent.client.history = _json.loads(f.read())

        if not os.path.isfile(prompt_file):
            print(f"[Error] 提示词文件不存在: {prompt_file}")
            sys.exit(1)

        with open(prompt_file, encoding="utf-8") as f:
            prompt = f.read()

    # 设置 peer_hint = False, task_dir = None (无干预文件)
    agent.config.peer_hint = False
    agent.task_dir = None
    agent.checkpoint_context = {"mode": "func", "out_path": out_path}

    output_lines: list[str] = []

    def on_chunk(chunk: object) -> None:
        _display_chunk(chunk)
        if isinstance(chunk, str):
            output_lines.append(chunk)

    try:
        terminal = _consume_prompt(agent, prompt, on_chunk, cancel_event=cancel_event)
    except KeyboardInterrupt:
        agent.abort()
        output_lines.append("\n[Interrupted]")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("".join(output_lines) + "\n\n[ROUND END]\n")
        return TerminalEvent(status=TerminalStatus.CANCELLED, reason="keyboard_interrupt")

    terminal_message = _terminal_message(terminal)
    if terminal_message and terminal.status != TerminalStatus.COMPLETED:
        output_lines.append(f"\n[{terminal.status.value}] {terminal_message}\n")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("".join(output_lines) + "\n\n[ROUND END]\n")
    print(f"\n[Func Mode] 输出已写入: {out_path}")

    return terminal


def _format_llm_error(exc: LLMError) -> str:
    """Return a compact user-facing LLM error message."""
    message = str(exc).strip()
    replacements = (
        "litellm.APIError: APIError: OpenAIException - ",
        "APIError: OpenAIException - ",
        "OpenAIException - ",
        "litellm.APIError: ",
    )
    for prefix in replacements:
        message = message.replace(prefix, "")
    message = re.sub(r"\s+", " ", message)
    if "Your request was blocked" in message:
        message += (
            " 服务端已拒绝该请求；请检查 API key、模型权限、网关策略或请求内容。"
        )
    return message


def _print_llm_error(exc: LLMError) -> None:
    print(f"\n[LLM Error] {_format_llm_error(exc)}", file=sys.stderr)


def _print_welcome(agent: ZeroAgent) -> None:
    """打印欢迎信息.

    Args:
        agent: ZeroAgent 实例.
    """
    try:
        model = agent.client.name
    except AttributeError:
        model = "unknown"
    workspace = os.path.abspath(agent.config.workspace_dir)
    tools_count = len(agent.registry.list_all())

    print(f"ZeroAgent — {tools_count} tools, model: {model}")
    print(f"Workspace: {workspace}")
    print(f"Max turns: {agent.config.max_turns}")
    print("Type /help for commands, Ctrl+C to interrupt, Ctrl+D to exit")
    print()


def _parse_reflect_args(values: list[str] | None) -> dict[str, str]:
    """Parse repeated KEY=VALUE reflect arguments."""
    parsed: dict[str, str] = {}
    for value in values or []:
        if "=" not in value:
            raise ValueError(f"--reflect-arg must be KEY=VALUE, got: {value}")
        key, raw = value.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"--reflect-arg key is empty: {value}")
        parsed[key] = raw
    return parsed


def _run_reflect(
    agent: ZeroAgent,
    module_path: str,
    init_args: Optional[dict[str, str]] = None,
    resume_prompt: Optional[str] = None,
) -> None:
    """Reflect 反射模式: 周期性检查并执行任务.

    Args:
        agent: ZeroAgent 实例.
        module_path: reflect 模块文件路径.
        init_args: 传给 reflect 模块 init() 的参数.
        resume_prompt: 热重启后的续跑提示（先恢复当前任务）.
    """
    from zero_agent.runners.reflect_runner import ReflectRunner

    runner = ReflectRunner(agent, module_path)
    try:
        if resume_prompt:
            terminal = _consume_prompt(agent, resume_prompt, _display_chunk)
            _display_terminal(terminal)
        runner.run_loop(init_args or {})
    except KeyboardInterrupt:
        print("\n[Reflect interrupted]")
        runner.stop()


if __name__ == "__main__":
    main()
