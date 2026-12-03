"""Reflect runner — 反射式任务调度器.

周期性调用 reflect 模块的 check() 方法，当返回任务字符串时自动唤醒 agent 执行。
支持模块热重载、ONCE 模式、/exit 优雅退出。

Usage:
    from zero_agent.runners.reflect_runner import ReflectRunner
    runner = ReflectRunner(agent, "reflect/autonomous.py")
    runner.run_loop()
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
from typing import Any, Callable, Optional
from zero_agent.core.types import TerminalEvent, TerminalStatus
from zero_agent.reflect.scheduler_state import ScheduledRun
from zero_agent.runners.agent_runner import _consume_agent_run

logger = logging.getLogger(__name__)


class ReflectRunner:
    """反射式任务运行器.

    包装 ZeroAgent，以固定间隔轮询 reflect 模块的 check() 接口。
    当 check() 返回任务字符串时，启动 agent.run(task) 执行任务，
    完成后根据 ONCE 标志决定是否退出。

    Attributes:
        agent: ZeroAgent 实例 (需要有 run(task) 方法).
        module_path: reflect 模块的文件路径.
        name: reflect 模块名称.
        _module: 当前加载的 reflect 模块对象.
        _mtime: 模块文件的最后修改时间（用于热重载检测）.
        _running: 是否在运行中.
    """

    def __init__(
        self,
        agent: Any,
        module_path: str,
        agent_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        """初始化 reflect runner.

        Args:
            agent: ZeroAgent 实例，必须有 run(task) 方法.
            module_path: reflect 模块文件路径，可以是绝对路径或相对于 cwd 的路径.
            agent_factory: 可选工厂；每次 durable 定时任务用它创建独立 agent，
                避免无关运行共享对话/工作状态与检查点.
        """
        self.agent = agent
        self.module_path = os.path.abspath(module_path)
        self.name = os.path.splitext(os.path.basename(self.module_path))[0]
        self._agent_factory = agent_factory
        self._module: Any = None
        self._mtime: float = 0.0
        self._running = False
        self._stop_event = threading.Event()

    def _load_module(self) -> Any:
        """加载或热重载 reflect 模块.

        Returns:
            加载的模块对象.
        """
        if not os.path.isfile(self.module_path):
            raise FileNotFoundError(f"Reflect 模块不存在: {self.module_path}")

        # 将模块所在目录加入 sys.path 以支持用户自定义模块的相对导入.
        # 注意: 这不是为了导入 zero_agent 自身 (zero_agent 已通过 pyproject.toml 安装),
        # 而是为了让用户 reflect 脚本能 import 同目录下的其他模块.
        mod_dir = os.path.dirname(self.module_path)
        if mod_dir not in sys.path:
            sys.path.insert(0, mod_dir)

        if self._module is None:
            spec = importlib.util.spec_from_file_location(
                self.name, self.module_path
            )
            mod = importlib.util.module_from_spec(spec)
            sys.modules[self.name] = mod  # register for future reload()
            spec.loader.exec_module(mod)
        else:
            mod = importlib.reload(self._module)

        self._module = mod
        self._mtime = os.path.getmtime(self.module_path)
        return mod

    def _maybe_reload(self) -> None:
        """检测模块文件是否变更，变更时热重载."""
        try:
            current_mtime = os.path.getmtime(self.module_path)
        except OSError:
            return
        if current_mtime > self._mtime:
            logger.info("Reflect 模块已变更，热重载 %s", self.module_path)
            self._module = self._load_module()

    def _get_interval(self) -> int:
        """获取模块定义的 check 间隔.

        Returns:
            间隔秒数，默认 5.
        """
        return getattr(self._module, "INTERVAL", 5)

    def _should_exit_after_run(self) -> bool:
        """检查是否触发后退出.

        Returns:
            True 如果 ONCE 模式.
        """
        return getattr(self._module, "ONCE", False)

    def _call_check(self) -> Optional[str]:
        """调用模块的 check() 方法.

        Returns:
            task 字符串 / None / '/exit'.

        Raises:
            Exception: check() 抛出异常时捕获并记录.
        """
        check_fn: Optional[Callable[[], Optional[str]]] = getattr(
            self._module, "check", None
        )
        if check_fn is None:
            logger.warning("Reflect 模块 %s 没有 check() 方法", self.name)
            return None
        return check_fn()

    def _call_init(self, args: Optional[dict] = None) -> None:
        """调用模块的 init() 方法（如果存在）.

        Args:
            args: 传递给 init() 的配置字典.
        """
        init_fn: Optional[Callable[[dict], None]] = getattr(
            self._module, "init", None
        )
        if init_fn is not None:
            init_fn(args or {})

    def _call_on_done(self, result: Any) -> None:
        """调用模块的 on_done() 方法（如果存在）.

        Args:
            result: 任务的 TerminalEvent 终态.
        """
        on_done_fn: Optional[Callable[[Any], None]] = getattr(
            self._module, "on_done", None
        )
        if on_done_fn is not None:
            on_done_fn(result)

    def _apply_module_write_roots(self, agent: Any = None) -> None:
        """把 reflect 模块声明的 WRITE_ROOTS 注入 agent 配置.

        模块可以在 workspace 之外产出报告（例如 ``sche_tasks/done/*.md``）。
        只有模块自己声明过的目录才会进入沙箱可写根与写入门禁白名单。
        """
        roots = getattr(self._module, "WRITE_ROOTS", ())
        config = getattr(agent or self.agent, "config", None)
        if not roots or config is None:
            return
        raw_current = getattr(config, "extra_write_roots", None)
        current = [str(path) for path in raw_current] if isinstance(raw_current, list) else []
        for raw in roots:
            path = os.path.abspath(str(raw))
            if path not in current:
                current.append(path)
        config.extra_write_roots = current

    def _build_scheduled_agent(self) -> Optional[Any]:
        """Create a fresh agent for one scheduled run, when possible.

        Scheduled runs must not inherit another run's conversation, handler
        working state or pending wait.  A real ``ZeroAgent`` gets a per-run
        instance built from a shallow config copy; the run's checkpoint session
        id is the only process-local attribute that must cross over.
        """
        if self._agent_factory is not None:
            try:
                return self._agent_factory()
            except Exception:
                logger.exception("为定时任务创建独立 agent 失败，回退到共享 agent")
                return None
        try:
            from zero_agent.core.agent import ZeroAgent
        except Exception:
            return None
        if not isinstance(self.agent, ZeroAgent):
            return None
        import copy as _copy

        try:
            return ZeroAgent(config=_copy.copy(self.agent.config))
        except Exception:
            logger.exception("为定时任务创建独立 agent 失败，回退到共享 agent")
            return None

    def _restore_scheduled_checkpoint(self, run: ScheduledRun, agent: Any) -> bool:
        """Restore the durable checkpoint that belongs to one scheduled run.

        Each scheduled run owns a checkpoint session id, so a waiting run can
        be resumed without touching checkpoints of unrelated runs.
        """

        config = getattr(agent, "config", None)
        sessions_dir = getattr(config, "sessions_dir", None) if config is not None else None
        if not sessions_dir:
            logger.error("无法恢复 %s: agent 缺少 sessions_dir", run.task_id)
            return False
        from zero_agent.core import checkpoint as checkpoint_store

        path = checkpoint_store.checkpoint_path(
            sessions_dir,
            run.checkpoint_session_id,
        )
        data = checkpoint_store.load(path)
        if not data:
            logger.error("无法恢复 %s: 检查点不存在 %s", run.task_id, path)
            return False
        restore = getattr(agent, "restore_checkpoint", None)
        if not callable(restore):
            logger.error("无法恢复 %s: agent 不支持 restore_checkpoint", run.task_id)
            return False
        try:
            restored = bool(restore(data))
        except Exception:
            logger.exception("恢复 %s 的检查点失败", run.task_id)
            return False
        if not restored:
            logger.error("恢复 %s 的检查点被拒绝 (session=%s)",
                         run.task_id, run.checkpoint_session_id)
        return restored

    def _run_scheduled(self, run: ScheduledRun) -> TerminalEvent:
        """Execute one durable scheduled run in an isolated agent/checkpoint."""

        base_config = getattr(self.agent, "config", None)
        previous_session_id: Any = None
        had_previous = False
        if base_config is not None and run.checkpoint_session_id:
            had_previous = hasattr(base_config, "_checkpoint_session_id")
            previous_session_id = getattr(base_config, "_checkpoint_session_id", None)
            base_config._checkpoint_session_id = run.checkpoint_session_id

        run_agent = self._build_scheduled_agent()
        owns_agent = run_agent is not None
        if run_agent is None:
            run_agent = self.agent
        run_config = getattr(run_agent, "config", None)
        if run_config is not None and run.checkpoint_session_id:
            run_config._checkpoint_session_id = run.checkpoint_session_id
        try:
            if run.kind == "resume":
                if not self._restore_scheduled_checkpoint(run, run_agent):
                    return TerminalEvent(
                        status=TerminalStatus.FAILED,
                        reason="checkpoint_missing",
                        text=(
                            f"无法恢复定时任务 {run.task_id} 的等待检查点 "
                            f"({run.checkpoint_session_id})"
                        ),
                    )
            else:
                # Never inherit a pending wait from an unrelated run.
                clear_pending = getattr(run_agent, "clear_pending_task", None)
                if callable(clear_pending):
                    clear_pending()
            return self._run_task(run, agent=run_agent)
        finally:
            if owns_agent:
                close = getattr(run_agent, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        logger.warning("关闭定时任务 agent 失败", exc_info=True)
            current_config = getattr(self.agent, "config", None)
            if current_config is not None and run.checkpoint_session_id:
                if had_previous:
                    current_config._checkpoint_session_id = previous_session_id
                else:
                    try:
                        del current_config._checkpoint_session_id
                    except AttributeError:
                        pass

    def _run_task(self, task: Any, agent: Any = None) -> TerminalEvent:
        """Execute one reflect task and retain the typed terminal return."""
        run_agent = agent or self.agent
        self._apply_module_write_roots(run_agent)
        scheduled = task if isinstance(task, ScheduledRun) else None
        kwargs: dict[str, Any] = {"record_activity": False}
        if scheduled is not None:
            kwargs.update(
                expected_artifacts=tuple(scheduled.expected_artifacts or ()),
                project_id=scheduled.project_id,
                task_kind=scheduled.task_kind,
            )
        try:
            if scheduled is not None:
                try:
                    gen = run_agent.run(task, **kwargs)
                except TypeError:
                    # Never drop the expected-artifact contract for a
                    # scheduled run; only loosen the optional routing kwargs.
                    try:
                        gen = run_agent.run(
                            task,
                            record_activity=False,
                            expected_artifacts=kwargs["expected_artifacts"],
                        )
                    except TypeError as exc:
                        return TerminalEvent(
                            status=TerminalStatus.FAILED,
                            reason="TypeError",
                            text=str(exc),
                        )
            else:
                try:
                    gen = run_agent.run(task, record_activity=False)
                except TypeError:
                    gen = run_agent.run(task)
        except Exception as exc:
            return TerminalEvent(
                status=TerminalStatus.FAILED,
                reason=type(exc).__name__,
                text=str(exc),
            )

        def on_chunk(chunk: Any) -> None:
            if isinstance(chunk, str):
                sys.stdout.write(chunk)
                sys.stdout.flush()

        try:
            return _consume_agent_run(gen, on_chunk)
        except KeyboardInterrupt:
            run_agent.abort()
            logger.info("Reflect 任务被中断: %s", task[:80])
            return TerminalEvent(
                status=TerminalStatus.CANCELLED,
                reason="keyboard_interrupt",
            )

    def _write_reflect_log(self, result: Any) -> None:
        """Append a reflect log entry to <workspace_dir>/reflect_logs/<name>_<date>.log.

        Args:
            result: The result returned from agent.run(), stringified for logging.
        """
        import datetime
        from pathlib import Path

        try:
            ws_dir = getattr(self.agent.config, "workspace_dir", None)
        except Exception:
            ws_dir = None
        log_root = Path(ws_dir) if ws_dir else Path.cwd()
        log_dir = log_root / "reflect_logs"
        log_dir.mkdir(parents=True, exist_ok=True)

        today = datetime.date.today().strftime("%Y-%m-%d")
        log_file = log_dir / f"{self.name}_{today}.log"

        now = datetime.datetime.now().strftime("%m-%d %H:%M")
        entry = f"[{now}]\n{result}\n\n"
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(entry)
        except OSError:
            pass
    def run_loop(self, init_args: Optional[dict] = None) -> None:
        """启动 reflect 主循环.

        1. 加载 reflect 模块
        2. 调用 init() 初始化
        3. 以 INTERVAL 秒间隔循环:
           a. 热重载检测
           b. check() 获取任务
           c. 有任务 → agent.run(task), on_done()
           d. ONCE 模式 → 退出
           e. '/exit' → 退出
           f. None → 休眠

        Args:
            init_args: 传递给 init() 的参数字典.
        """
        self._module = self._load_module()
        self._call_init(init_args)
        self._running = True
        self._stop_event.clear()

        logger.info(
            "Reflect runner 启动: %s (INTERVAL=%ds, ONCE=%s)",
            self.name,
            self._get_interval(),
            self._should_exit_after_run(),
        )

        while self._running:
            try:
                self._maybe_reload()
                task = self._call_check()
            except Exception:
                logger.exception("check() 调用失败")
                self._stop_event.wait(self._get_interval())
                continue

            if task is None:
                # 无任务，休眠（stop() 可立即打断）
                self._stop_event.wait(self._get_interval())
                continue

            if task == "/exit":
                logger.info("Reflect 模块返回 /exit，退出循环")
                self._running = False
                break

            # 有任务，执行
            logger.info("Reflect 触发任务: %s", task[:120])
            if isinstance(task, ScheduledRun):
                result = self._run_scheduled(task)
            else:
                result = self._run_task(task)
            try:
                self._call_on_done(result)
            except Exception:
                logger.exception("on_done() 调用失败")
            self._write_reflect_log(result)

            if self._should_exit_after_run():
                logger.info("ONCE 模式，任务完成后退出")
                self._running = False
                break

            post_delay = getattr(self._module, "POST_TASK_INTERVAL", self._get_interval())
            try:
                post_delay = max(1, int(post_delay))
            except (TypeError, ValueError):
                post_delay = max(1, int(self._get_interval()))
            self._stop_event.wait(post_delay)

        logger.info("Reflect runner 退出: %s", self.name)

    def stop(self) -> None:
        """停止 reflect 循环.（可从其他线程调用）"""
        self._running = False
        self._stop_event.set()
