"""subagent — 本地子 Agent 进程调度.

基于 subprocess 启动子 agent 进程并行执行任务，
复用 --task 文件 I/O 模式传递任务和收集结果.

用法:
    manager = SubAgentManager(max_workers=3)
    manager.submit("task1", "分析 data.csv 并生成报告")
    results = manager.run_all()
"""

from __future__ import annotations

import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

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
    WORKER_RESULT_ENV,
    WorkerLifetime,
    WorkerOwners,
    append_subagent_event,
    stop_owned_workers,
    subagent_record,
    take_subagent_cancel,
    worker_owner_lease,
)
from zero_agent.utils.upgrade import pinned_module_argv


@dataclass
class SubAgentTask:
    """子 agent 任务描述.

    Attributes:
        task_id: 任务唯一标识.
        prompt: 任务描述文本.
        io_dir: 任务 I/O 目录.
        status: pending/running/done/failed/cancelled/budget_exhausted.
        result: 子 agent 输出内容.
    """

    task_id: str
    prompt: str
    io_dir: str = ""
    process: Any = None
    status: str = "pending"
    result: str = ""
    error: str = ""
    agent_id: str = field(default_factory=lambda: f"subagent-{uuid.uuid4().hex}")
    parent_id: str = ""
    session_id: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = 0.0
    reason: str = ""


class SubAgentManager:
    """子 Agent 进程管理器.

    负责创建任务目录、启动子进程、监控状态、收集结果.

    Attributes:
        max_workers: 最大并行子进程数.
        tasks: 已提交的任务列表.
        budget_seconds: 从第一次 run_all 起共享的本地耗时上限，包含排队时间.
    """

    def __init__(
        self,
        max_workers: int = 3,
        base_dir: Optional[str] = None,
        *,
        budget_seconds: float = 1800,
        parent_id: str = "",
        session_id: str = "",
        registry_path: str = "",
    ) -> None:
        """Bind the owner once; never use registry contents as process handles."""
        self.max_workers = max(1, int(max_workers))
        self._base_dir = os.path.abspath(base_dir or "subagent_tasks")
        self.budget_seconds = float(budget_seconds)
        if not math.isfinite(self.budget_seconds) or self.budget_seconds < 0:
            raise ValueError("budget_seconds must be finite and non-negative")
        self.parent_id = parent_id or os.environ.get(PARENT_AGENT_ID_ENV, "").strip() or f"manager-{uuid.uuid4().hex}"
        self.session_id = session_id or os.environ.get(SESSION_ID_ENV, "").strip() or f"local-{uuid.uuid4().hex}"
        path = registry_path or os.environ.get(REGISTRY_ENV, "").strip()
        self.registry_path = os.path.abspath(path) if path else ""
        inherited = os.environ.get(DEADLINE_ENV)
        self._deadline = float(inherited) if inherited else None
        if self._deadline is not None and not math.isfinite(self._deadline):
            raise ValueError("invalid inherited subagent deadline")
        # Nested workers must not leave the top-level worker's process group.
        self._own_groups = os.name == "posix" and os.environ.get(MANAGED_GROUP_ENV) != "1"
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._owned_dirs: set[str] = set()
        self._by_id: dict[str, SubAgentTask] = {}
        self._running: dict[str, subprocess.Popen] = {}
        self._leases: dict[str, WorkerLifetime] = {}
        self._next_batch = 0
        self.tasks: List[SubAgentTask] = []

    def submit(
        self, task_id: str, prompt: str, *, parent_task_id: str | None = None,
    ) -> SubAgentTask:
        """Queue work. An optional local parent must already belong to this manager."""
        with self._lock:
            if (not task_id.strip() or task_id in {".", ".."} or "/" in task_id
                    or "\\" in task_id or os.path.splitdrive(task_id)[0] or task_id in self._by_id):
                raise ValueError("task_id must be a unique directory name")
            parent_id = self.parent_id
            if parent_task_id is not None:
                parent = self._by_id.get(parent_task_id)
                if parent is None or parent.status in {"cancelled", "budget_exhausted"}:
                    raise ValueError("unknown or stopped parent task")
                parent_id = parent.agent_id
            task = SubAgentTask(
                task_id, prompt, os.path.join(self._base_dir, task_id),
                parent_id=parent_id, session_id=self.session_id,
            )
            self.tasks.append(task)
            self._by_id[task_id] = task
            return task

    def _transition(self, task: SubAgentTask, status: str, reason: str = "") -> None:
        task.status = status
        task.updated_at = time.time()
        task.reason = reason
        if status != "running":
            self._running.pop(task.task_id, None)
            take_subagent_cancel(self.registry_path, task.agent_id)
        if self.registry_path:
            pid = getattr(task.process, "pid", None)
            event = subagent_record(
                task.agent_id, task.parent_id, task.io_dir, pid,
                bool(pid and self._own_groups), name=task.task_id,
            )
            event.update(
                session_id=task.session_id, task_id=task.task_id, created_at=task.created_at,
                updated_at=task.updated_at, status="completed" if status == "done" else status,
                cancel_supported=True, terminal=status != "running", reason=reason,
            )
            append_subagent_event(self.registry_path, event)
        if status != "running" and (lease := self._leases.pop(task.task_id, None)):
            lease.close()

    def cancel(self, task_id: str) -> bool:
        """Stop this local task and its descendants, never a sibling or a registry PID."""
        with self._lock:
            root = self._by_id.get(task_id)
            if root is None:
                return False
            # Parents are always submitted first, so a single pass is sufficient.
            branch = {root.agent_id}
            for task in self.tasks:
                if task.parent_id in branch:
                    branch.add(task.agent_id)
            return self._stop([t for t in self.tasks if t.agent_id in branch], "cancelled")

    def cancel_all(self) -> bool:
        """Cancel outstanding work on this manager only, including queued work."""
        with self._lock:
            return self._stop(self.tasks, "cancelled")

    def _stop(self, tasks: list[SubAgentTask], status: str) -> bool:
        active = [t for t in tasks if t.status in {"running", "pending"}]
        workers = []
        for task in active:
            proc = self._running.get(task.task_id)
            if proc is not None and proc.returncode is None:
                workers.append((proc, self._own_groups))
        stop_owned_workers(workers)
        for task in active:
            task.error = status
            reason = status
            if not self._own_groups and task.task_id in self._running:
                reason = f"{status}_direct_child_only"
            self._transition(task, status, reason)
        return bool(active)

    def run_all(self) -> Dict[str, Any]:
        """执行所有 pending 任务并等待完成.

        最多同时运行 max_workers 个子进程。
        通过轮询 process.poll() 检测进程完成。

        Returns:
            {task_id: {"status": str, "result": str, "error": str}}
        """
        with self._run_lock:
            with self._lock:
                batch = self.tasks[self._next_batch:]
                self._next_batch = len(self.tasks)
                if not batch:
                    return {}
                limit = time.monotonic() + self.budget_seconds
                if self._deadline is None or limit < self._deadline:
                    self._deadline = limit
            try:
                with WorkerOwners(os.environ) as parents:
                    self._run_batch(batch, self._deadline, parents)
            except BaseException:
                with self._lock:
                    self._stop(batch, "cancelled")
                raise
            return {t.task_id: {"status": t.status, "result": t.result, "error": t.error} for t in batch}

    def _run_batch(self, batch: list[SubAgentTask], deadline: float, parents: WorkerOwners) -> None:
        pending = deque(batch)
        while True:
            with self._lock:
                if not parents.active():
                    self._stop(batch, "cancelled")
                    return
                for task_id, proc in list(self._running.items()):
                    if task_id not in self._running:  # cancelled by a parent in this pass
                        continue
                    task = self._by_id[task_id]
                    if take_subagent_cancel(self.registry_path, task.agent_id):
                        self.cancel(task_id)
                        continue
                    code = proc.poll()
                    if code is not None:
                        self._finish(self._by_id[task_id], code)
                if time.monotonic() >= deadline:
                    self._stop(batch, "budget_exhausted")
                    return
                while pending and len(self._running) < self.max_workers:
                    if time.monotonic() >= deadline:
                        self._stop(batch, "budget_exhausted")
                        return
                    task = pending.popleft()
                    if task.status != "pending":
                        continue
                    try:
                        # Never accept stale outputs or remove an existing directory.
                        os.makedirs(self._base_dir, exist_ok=True)
                        try:
                            os.mkdir(task.io_dir, mode=0o700)
                        except FileExistsError:
                            task.io_dir = tempfile.mkdtemp(prefix=f"{task.task_id}-", dir=self._base_dir)
                        self._owned_dirs.add(task.io_dir)
                        self._launch(task)
                    except (OSError, ValueError) as exc:
                        task.error = f"Launch failed: {exc}"
                        self._transition(task, "failed", "launch_failed")
                if not self._running:
                    return
            time.sleep(max(0, min(0.05, deadline - time.monotonic())))

    def _finish(self, task: SubAgentTask, code: int) -> None:
        if code == 0:
            try:
                task.result = self._collect_result(task)
            except (OSError, UnicodeError) as exc:
                task.error = str(exc)
                self._transition(task, "failed", "unreadable_output")
                return
            if task.result.replace("[ROUND END]", "").strip():
                self._transition(task, "done")
            else:
                task.error = "Process exited successfully without producing output.txt or output.md"
                self._transition(task, "failed", "empty_output")
            return
        if code in (-signal.SIGTERM, MANAGED_TASK_EXITS["cancelled"]):
            # Desktop can signal a worker directly, bypassing cancel().
            self.cancel(task.task_id)
            return
        for reason, exit_code in MANAGED_TASK_EXITS.items():
            if code == exit_code:
                task.error = reason
                self._transition(task, "failed" if reason == "waiting" else reason, reason)
                return
        task.error = f"Exit code: {code}"
        try:
            with open(os.path.join(task.io_dir, "stderr.log"), "rb") as stderr:
                stderr.seek(max(0, os.fstat(stderr.fileno()).st_size - 4000))
                details = stderr.read().decode("utf-8", errors="replace").strip()
            if details:
                task.error += f"\n{details}"
        except OSError:
            pass
        self._transition(task, "failed", "process_failed")

    def _launch(self, task: SubAgentTask) -> None:
        """创建 I/O 目录并启动子进程.

        写入 input.txt (GA 兼容), 使用 --task IODIR --nobg -q 命令.

        Args:
            task: 待启动的任务.
        """
        os.makedirs(task.io_dir, exist_ok=True)

        # 写入输入文件 (input.txt, GA 兼容)
        input_path = os.path.join(task.io_dir, "input.txt")
        with open(input_path, "w", encoding="utf-8") as f:
            f.write(task.prompt)

        cmd = pinned_module_argv("zero_agent.runners.cli", "--task", task.io_dir, "--nobg", "-q")

        stderr_path = os.path.join(task.io_dir, "stderr.log")
        child_env = os.environ.copy()
        for key in ("ZA_RESUME_CHECKPOINT", "ZA_AGENT_SESSION_ID", "ZA_HOT_RESTART", WORKER_RESULT_ENV, OWNER_CHAIN_ENV):
            child_env.pop(key, None)
        child_env[PARENT_AGENT_ID_ENV] = task.parent_id
        child_env[SESSION_ID_ENV] = task.session_id
        child_env[REGISTRY_ENV] = self.registry_path
        child_env[MANAGED_AGENT_ID_ENV] = task.agent_id
        child_env[MANAGED_GROUP_ENV] = "1" if os.name == "posix" else "0"
        if self._deadline is not None:
            child_env[DEADLINE_ENV] = str(self._deadline)
        child_env[EXIT_AFTER_ROUND_ENV] = "1"
        lease = worker_owner_lease(self.registry_path, task.agent_id)
        self._leases[task.task_id] = lease
        lease.extend(child_env)
        with open(stderr_path, "ab") as stderr_file:
            task.process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                close_fds=True,
                start_new_session=self._own_groups,
                env=child_env,
            )
        self._running[task.task_id] = task.process
        self._transition(task, "running")

    @staticmethod
    def _collect_result(task: SubAgentTask) -> str:
        """读取子 agent 的输出文件.

        优先读 output.txt (GA 兼容), 回退 output.md (旧格式).

        Args:
            task: 已完成的任务.

        Returns:
            输出内容字符串.
        """
        output_txt = os.path.join(task.io_dir, "output.txt")
        if os.path.isfile(output_txt):
            with open(output_txt, "r", encoding="utf-8") as f:
                return f.read()
        output_md = os.path.join(task.io_dir, "output.md")
        if os.path.isfile(output_md):
            with open(output_md, "r", encoding="utf-8") as f:
                return f.read()
        return ""

    def cleanup(self) -> None:
        """Stop all owned work before removing only directories we created."""
        with self._lock:
            self.cancel_all()
            for directory in self._owned_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            self._owned_dirs.clear()


def create_subagent_prompt(subtasks: List[Dict[str, str]]) -> str:
    """生成供宿主编排器执行的子任务清单。

    原生工具注册表不暴露 ``subagent_run``。返回文本只用于
    ``SubAgentManager`` 或其他宿主侧 runner 的编排交接，不能让模型
    调用不存在的工具。
    """
    lines = ["[SubAgent] 请由宿主编排器并行执行以下任务:", ""]
    for i, st in enumerate(subtasks, 1):
        lines.append(f"{i}. **{st['id']}**: {st['prompt']}")
    lines.extend(("", f"共 {len(subtasks)} 个子任务。", "宿主完成全部任务后汇总结果。"))
    return "\n".join(lines)
