"""Scheduled-task reflect module with durable, resumable runs.

The scheduler keeps one ledger entry per scheduled task.  A triggered run gets
a durable identity (``run_id`` + checkpoint session id), so a run that pauses
for human approval can be resumed later without rerunning unrelated tasks and
without duplicating replies.  Waiting runs are never retried by the schedule
clock.

The module still exposes the legacy reflect contract:
``INTERVAL`` / ``check() -> str|None`` / ``on_done(result)``.  Fresh triggers
return a :class:`ScheduledRun`, which is a ``str`` subclass, so older reflect
modules and tests that only compare strings keep working.
"""

import os, json, re, time as _time, socket as _socket, logging
from datetime import datetime, timedelta

from zero_agent.core.config import project_root
from zero_agent.core.types import TerminalStatus
from zero_agent.memory.compress_session import batch_process
from zero_agent.core.config import load_default_config
from zero_agent.reflect import scheduler_state as _state
from zero_agent.reflect import run_registry

# 端口锁：防止重复启动，bind失败时runner会直接崩溃退出
# reload时mod.__dict__保留_lock，跳过重复绑定
try: _lock
except NameError:
    _lock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    _lock_port = int(os.environ.get("ZA_SCHED_LOCK_PORT", "45762"))
    _lock.bind(('127.0.0.1', _lock_port)); _lock.listen(1)

# 进程身份：新进程/热重启后旧 ledger 里的 running 条目说明上个进程已崩溃。
# try/except 保持 reload 后 token 不变（importlib.reload 复用模块字典）。
try: _PROCESS_TOKEN
except NameError:
    _PROCESS_TOKEN = f"{os.getpid()}:{_time.time_ns()}:{os.urandom(4).hex()}"

try: _pending_claim
except NameError:
    _pending_claim = None

INTERVAL = 120
ONCE = False

_dir = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.abspath(
    os.environ.get("ZA_SCHED_TASKS_DIR") or str(project_root() / "sche_tasks")
)
DONE  = os.path.join(TASKS, 'done')
# 报告目录：reflect runner 把它注入可写根，让沙箱与写入门禁允许写下执行报告
WRITE_ROOTS = (DONE,)
_LOG  = os.path.join(TASKS, 'scheduler.log')
STATE = os.path.join(TASKS, '.state.json')
# 旧版本把账本写成 state.json，会被 check() 当成任务定义解析；迁移后删除
_LEGACY_STATE = os.path.join(TASKS, 'state.json')
_active_task_id = None
_active_run = None
_active_started_monotonic = None

os.makedirs(DONE, exist_ok=True)

# --- 日志 ---
_logger = logging.getLogger('scheduler')
if not _logger.handlers:
    _logger.setLevel(logging.INFO)
    _fh = logging.FileHandler(_LOG, encoding='utf-8')
    _fh.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s',
                                        datefmt='%Y-%m-%d %H:%M'))
    _logger.addHandler(_fh)

# 默认最大延迟窗口（小时），超过此时间不触发
DEFAULT_MAX_DELAY = 6
_l4_t = 0  # last L4 archive time

def _parse_cooldown(repeat):
    """解析repeat为冷却时间(比实际周期略短,防漂移)"""
    if repeat == 'once': return timedelta(days=999999)
    if repeat in ('daily', 'weekday'): return timedelta(hours=20)
    if repeat == 'weekly': return timedelta(days=6)
    if repeat == 'monthly': return timedelta(days=27)
    if repeat.startswith('every_'):
        try:
            parts = repeat.split('_')
            n = int(parts[1].rstrip('hdm'))
            u = parts[1][-1]
            if u == 'h': return timedelta(hours=n)
            if u == 'm': return timedelta(minutes=n)
            if u == 'd': return timedelta(days=n)
        except (ValueError, IndexError):
            pass  # fall through to warning below
    if repeat == 'cron':
        return timedelta(seconds=INTERVAL)
    _logger.warning(f'Unknown repeat type: {repeat}, fallback to 20h cooldown')
    return timedelta(hours=20)


def _match_cron(cron_expr: str, now: datetime) -> bool:
    """检查当前时间是否匹配 cron 表达式 (5 字段: M H DoM Mon DoW).

    Args:
        cron_expr: "M H DoM Mon DoW" 格式的 cron 字符串.
        now: 当前 datetime.

    Returns:
        True 表示匹配.
    """
    try:
        parts = cron_expr.strip().split()
        if len(parts) != 5:
            return False
        minutes, hours, dom, month, dow = parts
        if not _match_field(minutes, now.minute, 0, 59):
            return False
        if not _match_field(hours, now.hour, 0, 23):
            return False
        if not _match_field(dom, now.day, 1, 31):
            return False
        if not _match_field(month, now.month, 1, 12):
            return False
        if not _match_field(dow, now.isoweekday() % 7, 0, 6):
            return False
        return True
    except Exception:
        return False


def _match_field(pattern: str, value: int, lo: int, hi: int) -> bool:
    """匹配单个 cron 字段，支持 * , - / 语法.

    Args:
        pattern: cron 字段模式（如 "1-5", "*/15", "1,3,5"）.
        value: 当前时间值.
        lo: 合法范围下界.
        hi: 合法范围上界.

    Returns:
        True 表示匹配.
    """
    if pattern == "*":
        return True
    for part in pattern.split(","):
        step = 1
        if "/" in part:
            part, step_str = part.split("/", 1)
            step = int(step_str)
        if "-" in part:
            start, end = map(int, part.split("-", 1))
            if start <= value <= end and (value - start) % step == 0:
                return True
        else:
            try:
                if int(part) == value:
                    return True
            except ValueError:
                continue
    return False

def _last_run(tid, done_files):
    """找最近一次执行时间"""
    latest = None
    for df in done_files:
        if not df.endswith(f'_{tid}.md'): continue
        try:
            t = datetime.strptime(df[:15], '%Y-%m-%d_%H%M')
            if latest is None or t > latest: latest = t
        except: continue
    return latest

def _read_ledger(path):
    """读取账本文件；只有形如 {"tasks": {...}} 的内容才算账本，否则 None."""
    return _state.read_ledger(path)


def _load_state():
    return _state.load_state(TASKS)


def _save_state(state):
    _state.save_state(state, TASKS)


def _task_state(state, tid):
    return _state.task_state(state, tid)


def _read_task(tid):
    return _state.read_task(tid, TASKS)


def _retry_delay_minutes(task, attempts):
    base = int(task.get("retry_delay_minutes", 10))
    return min(base * (2 ** max(0, attempts - 1)), 360)


def _max_retries(task):
    try:
        return max(1, int(task.get("max_retries", 3)))
    except (TypeError, ValueError):
        return 3


def _run_checkpoint_session_id(run_id: str) -> str:
    """Return the checkpoint identity for one durable scheduled run."""

    return "sched-" + re.sub(r"[^A-Za-z0-9._-]", "_", str(run_id))[:150]


def _new_run_id(tid: str, now_ts: float) -> str:
    """Return a durable, collision-resistant run identity."""

    return f"{tid}-{int(now_ts)}-{os.urandom(4).hex()}"


def _report_path(tid: str, now: datetime) -> str:
    """Return the absolute report path handed to the model."""

    stamp = now.strftime('%Y-%m-%d_%H%M')
    return os.path.join(DONE, f'{stamp}_{tid}.md')


def _fresh_prompt(tid: str, report_path: str, prompt: str) -> str:
    """Build the historical scheduled-task prompt verbatim."""

    return (
        f'[定时任务] {tid}\n'
        f'[报告路径] {report_path}\n\n'
        f'先读 scheduled_task_sop 了解执行流程，然后执行以下任务：\n\n'
        f'{prompt}\n\n'
        f'完成后将执行报告写入 {report_path}。'
    )


def _extract_waiting(result) -> dict:
    """Extract the human-visible waiting payload from a terminal event."""

    raw = getattr(result, "data", None)
    data = raw if isinstance(raw, dict) else {}
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(payload, dict):
        payload = {}
    question = str(payload.get("question") or "Waiting for user input")
    raw_candidates = payload.get("candidates")
    candidates = [str(item) for item in raw_candidates] if isinstance(raw_candidates, list) else []
    approval = data.get("approval") if isinstance(data, dict) else None
    fingerprint = ""
    if isinstance(approval, dict):
        fingerprint = str(approval.get("fingerprint") or "")
    if fingerprint:
        kind = "approval"
    elif set(candidates) == {"接受 PARTIAL 并完成", "继续修复"}:
        kind = "plan_partial_acceptance"
    else:
        kind = "ask_user"
    return {
        "kind": kind,
        "question": question,
        "candidates": candidates,
        "approval": approval if isinstance(approval, dict) else {},
        "since": _time.time(),
    }


def _fail_and_schedule_retry(entry, task, repeat: str, now_ts: float, reason: str) -> None:
    """Mark one run failed and arm its bounded retry backoff."""

    attempts = int(entry.get("attempts") or 1)
    entry["last_error"] = reason
    entry["waiting"] = {}
    entry["wait_id"] = ""
    entry["owner_pid"] = 0
    entry["owner_token"] = ""
    if repeat == "once" and attempts >= _max_retries(task):
        entry["last_status"] = "gave_up"
        entry["next_retry_at"] = 0.0
        _logger.error("GAVE UP %s after %d attempts: %s", task.get("_tid", "?"), attempts, reason)
        return
    delay_minutes = _retry_delay_minutes(task, attempts)
    entry["last_status"] = "failed"
    entry["next_retry_at"] = now_ts + delay_minutes * 60
    _logger.warning(
        "FAILED %s attempts=%d next_retry_in=%dmin: %s",
        task.get("_tid", "?"), attempts, delay_minutes, reason,
    )


def _recover_running_entry(tid: str, entry: dict, task: dict, now_ts: float) -> bool:
    """Recover a ``running`` ledger entry when its owning process is gone.

    Returns:
        True when the entry was rewritten and the state should be saved.
    """

    if entry.get("last_status") != "running":
        return False
    token = str(entry.get("owner_token") or "")
    if token == _PROCESS_TOKEN:
        # check() has neither an executing run nor a claim awaiting a durable save.
        reason = "scheduler has no active owner for the run"
    elif token:
        reason = "scheduler restarted while the run was active"
    else:
        # Ledger written before durable ownership existed: keep the historical
        # timeout-based recovery instead of declaring a live run dead.
        started = float(entry.get("last_started_at") or 0)
        timeout = int(task.get("timeout_minutes", 120)) * 60
        if now_ts - started < timeout:
            return False
        reason = "run timed out"

    attempts = int(entry.get("attempts") or 1)
    repeat = str(task.get("repeat") or "daily")
    entry["last_finished_at"] = now_ts
    task = dict(task)
    task["_tid"] = tid
    entry["last_status"] = "failed"
    _fail_and_schedule_retry(entry, task, repeat, now_ts, reason)
    # _fail_and_schedule_retry logs FAILED; a crash is worth its own line.
    _logger.warning("CRASH RECOVERED %s attempts=%d: %s", tid, attempts, reason)
    return True


def _begin_run(run):
    global _active_task_id, _active_run, _active_started_monotonic
    _active_task_id = run.task_id
    _active_run = run
    _active_started_monotonic = _time.monotonic() if run.budget_seconds is not None else None
    return run


def _commit_run_claim(state, run, reply=None):
    global _pending_claim
    # A save can fail after the new ledger is visible. Keep the exact launch
    # and reply until a later check can confirm the claim is durable.
    _pending_claim = (run, reply)
    _save_state(state)
    _pending_claim = None
    if reply is not None:
        _state.clear_reply(run.task_id, TASKS, entry=reply)
        _logger.info("RESUME %s run=%s reply=%s", run.task_id, run.run_id, run.reply_id)
    return _begin_run(run)


def on_done(result):
    """Persist the terminal state of the run launched by ``check()``."""

    global _active_task_id, _active_run, _active_started_monotonic
    tid = _active_task_id
    if not tid:
        return
    run, started = _active_run, _active_started_monotonic
    _active_task_id = _active_run = _active_started_monotonic = None
    run_id = run.run_id if run is not None else None
    elapsed = run.execution_elapsed if run is not None else None
    if elapsed is None and started is not None:
        elapsed = _time.monotonic() - started
    now_ts = _time.time()
    task = _read_task(tid)
    repeat = str(task.get("repeat") or "daily")
    state = _load_state()
    entry = _task_state(state, tid)
    if run_id and entry.get("run_id") and str(entry.get("run_id")) != run_id:
        # A delayed terminal from an older run must not overwrite the current
        # run's waiting/retry state.
        _logger.warning("IGNORE stale terminal for %s run=%s current=%s",
                        tid, run_id, entry.get("run_id"))
        return
    entry["last_finished_at"] = now_ts
    if elapsed is not None and entry.get("budget_seconds") is not None:
        entry["budget_seconds"] = max(0.0, entry["budget_seconds"] - max(0.0, elapsed))
    status = getattr(result, "status", None)
    task = dict(task)
    task["_tid"] = tid

    if status == TerminalStatus.COMPLETED:
        entry["last_status"] = "success"
        entry["next_retry_at"] = 0.0
        # Backoff is per failure streak: a healthy task must not inherit the
        # attempt counter of an earlier incident and jump straight to the cap.
        entry["attempts"] = 0
        entry["last_error"] = ""
        entry["waiting"] = {}
        entry["wait_id"] = ""
        entry["owner_pid"] = 0
        entry["owner_token"] = ""
        _logger.info("DONE %s", tid)
    elif status in {TerminalStatus.CANCELLED, TerminalStatus.BUDGET_EXHAUSTED}:
        # A stop or exhausted budget must not silently buy another attempt.
        entry.update(last_status=status.value, last_error=getattr(result, "reason", ""),
                     next_retry_at=0.0, attempts=0, waiting={}, wait_id="",
                     owner_pid=0, owner_token="")
    elif status == TerminalStatus.WAITING:
        # A blocked run is not a failure: never schedule a retry for it and
        # keep the durable run/checkpoint identity so a reply can resume it.
        waiting = _extract_waiting(result)
        epoch = int(entry.get("waiting_epoch") or 0) + 1
        wait_id = f"{entry.get('run_id') or tid}-w{epoch}"
        entry["last_status"] = "waiting"
        entry["next_retry_at"] = 0.0
        entry["waiting_epoch"] = epoch
        entry["wait_id"] = wait_id
        waiting["wait_id"] = wait_id
        entry["waiting"] = waiting
        entry["last_error"] = ""
        entry["owner_pid"] = 0
        entry["owner_token"] = ""
        _logger.info(
            "WAITING %s kind=%s run=%s: %s",
            tid, waiting.get("kind"), entry.get("run_id"),
            str(waiting.get("question") or "")[:160],
        )
    else:
        reason = str(
            getattr(result, "reason", "")
            or getattr(result, "text", "")
            or (status.value if hasattr(status, "value") else status)
            or "failed"
        )
        _fail_and_schedule_retry(entry, task, repeat, now_ts, reason)
    run_registry.update(state, entry, getattr(result, "certificate", None))
    _save_state(state)
    run_registry.dispatch(state, TASKS, now_ts)


def _resume_waiting_run(state: dict, now_ts: float):
    """Return a resume ScheduledRun for the first waiting task with a reply."""

    entries = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    waiting_ids = [
        tid for tid, entry in entries.items()
        if isinstance(entry, dict) and entry.get("last_status") == "waiting"
    ]
    waiting_ids.sort(key=lambda tid: float((entries[tid].get("waiting") or {}).get("since") or 0))
    for tid in waiting_ids:
        entry = entries[tid]
        pending = _state.read_reply(tid, TASKS, entry=entry)
        if pending is None:
            continue
        reply_id = str(pending.get("id") or "")
        consumed = [str(item) for item in entry.get("consumed_replies") or []]
        if not reply_id or reply_id in consumed:
            # Crash between consuming and deleting the inbox file; the reply
            # must never resume a second time.
            _state.clear_reply(tid, TASKS, entry=entry)
            continue
        entry_run_id = str(entry.get("run_id") or "")
        entry_wait_id = str(entry.get("wait_id") or "")
        task = _read_task(tid)
        report_path = str(
            entry.get("report_path")
            or task.get("report_path")
            or _report_path(tid, datetime.now())
        )
        if not os.path.isabs(report_path):
            report_path = os.path.abspath(report_path)

        run_id = entry_run_id or _new_run_id(tid, now_ts)
        checkpoint_id = str(entry.get("checkpoint_session_id") or _run_checkpoint_session_id(run_id))
        entry["run_id"] = run_id
        entry["checkpoint_session_id"] = checkpoint_id

        # Consume the reply durably before launching the run: a crash after
        # this point marks the run failed instead of replaying the reply.
        consumed.append(reply_id)
        entry["consumed_replies"] = consumed[-_state.MAX_CONSUMED_REPLIES:]
        entry["last_status"] = "running"
        entry["last_started_at"] = now_ts
        entry["last_reply_at"] = now_ts
        entry["last_error"] = ""
        entry["owner_pid"] = os.getpid()
        entry["owner_token"] = _PROCESS_TOKEN
        run_registry.update(state, entry)
        run = _state.ScheduledRun(
            str(pending.get("text") or ""),
            kind="resume",
            task_id=tid,
            run_id=run_id,
            checkpoint_session_id=checkpoint_id,
            report_path=report_path,
            project_id=str(entry.get("project_id") or task.get("project_id") or ""),
            task_kind=str(entry.get("task_kind") or task.get("task_kind") or ""),
            expected_artifacts=(report_path,),
            reply_id=reply_id,
            wait_id=entry_wait_id,
            budget_seconds=entry.get("budget_seconds"),
            child_registry_path=str(_state.child_registry_path(TASKS, run_id)),
        )
        return _commit_run_claim(state, run, pending)
    return None


def check():
    global _l4_t, _pending_claim
    if _active_run is not None:
        return None

    # L4 archive cron (silent, every 12h)
    if _time.time() - _l4_t > 43200:
        _l4_t = _time.time()
        try:
            cfg = load_default_config()
            raw_dir = os.path.abspath(
                os.environ.get("ZA_MODEL_RESPONSES_DIR") or cfg.sessions_dir
            )
            l4_dir = os.path.abspath(
                os.environ.get("ZA_L4_DIR")
                or os.path.join(cfg.memory_dir, "L4_raw_sessions")
            )
            r = batch_process(raw_dir, l4_dir, dry_run=False)
            print(f'[L4 cron] {r}')
            _logger.info('L4 cron %s', r)
        except Exception as e:
            _logger.error(f'L4 archive failed: {e}')

    if not os.path.isdir(TASKS): return None
    now = datetime.now()
    now_ts = _time.time()
    os.makedirs(DONE, exist_ok=True)
    state = _load_state()
    entries = state["tasks"]
    if _pending_claim is not None:
        run, reply = _pending_claim
        entry = entries.get(run.task_id, {})
        if (entry.get("last_status") == "running" and entry.get("run_id") == run.run_id
                and entry.get("owner_token") == _PROCESS_TOKEN):
            return _commit_run_claim(state, run, reply)
        # A failure before the atomic replacement left the previous state intact.
        _pending_claim = None

    recovered = False
    for tid, entry in entries.items():
        if entry.get("last_status") == "running" and entry.get("consumed_replies"):
            # A crash after consumption may leave its inbox file behind.
            _state.clear_reply(tid, TASKS, entry=entry)
        if _recover_running_entry(tid, entry, _read_task(tid), now_ts):
            run_registry.update(state, entry)
            recovered = True
    if recovered:
        _save_state(state)
    run_registry.dispatch(state, TASKS, now_ts)

    # Targeted resume first: replies are consumed only for the task named by
    # the user, and only one run may execute at a time.
    resumed = _resume_waiting_run(state, _time.time())
    if resumed is not None:
        return resumed

    done_files = set(os.listdir(DONE))
    for f in sorted(os.listdir(TASKS)):
        if f.startswith('.') or not f.endswith('.json'): continue
        tid = f[:-5]
        try:
            with open(os.path.join(TASKS, f), encoding='utf-8') as fp:
                task = json.loads(fp.read())
        except Exception as e:
            _logger.error(f'JSON parse error for {f}: {e}')
            continue
        if not isinstance(task, dict):
            _logger.error(f'Invalid task payload for {f}: expected object')
            continue
        if not _state.task_enabled(task):
            continue

        entry = _task_state(state, tid)
        status = str(entry.get("last_status") or "")
        # A blocked or live run must never be retriggered by the schedule clock.
        if status in {"running", "waiting"}:
            continue

        repeat = task.get('repeat', 'daily')
        cron_expr = task.get('cron', '')

        if repeat == "once" and status in {"success", "gave_up", "cancelled", "budget_exhausted"}:
            continue

        if float(entry.get("next_retry_at") or 0) > now_ts:
            continue

        if cron_expr:
            # cron 模式：使用 cron 表达式匹配
            if not _match_cron(cron_expr, now):
                continue
            repeat = 'cron'
        else:
            # schedule 模式：HH:MM 时间匹配
            sched = task.get('schedule', '00:00')
            try:
                h, m = map(int, sched.split(':'))
            except Exception as e:
                _logger.error(f'Invalid schedule format in {f}: {sched!r} ({e})')
                continue

            # weekday任务：周末跳过
            if repeat == 'weekday' and now.weekday() >= 5:
                continue

            # 还没到schedule时间就跳过
            if now.hour < h or (now.hour == h and now.minute < m):
                continue

            # 执行窗口检查：超过max_delay小时则跳过
            max_delay = task.get('max_delay_hours', DEFAULT_MAX_DELAY)
            sched_minutes = h * 60 + m
            now_minutes = now.hour * 60 + now.minute
            if (now_minutes - sched_minutes) > max_delay * 60:
                _logger.info(f'SKIP {tid}: {now_minutes - sched_minutes}min past schedule, '
                             f'exceeds max_delay={max_delay}h')
                continue

        if cron_expr:
            max_delay = task.get('max_delay_hours', DEFAULT_MAX_DELAY)
            sched = cron_expr
        else:
            sched = task.get('schedule', '00:00')

        # 检查冷却
        last = _last_run(tid, done_files)
        last_success = (
            float(entry.get("last_finished_at") or 0)
            if status in {"success", "cancelled", "budget_exhausted"}
            else 0.0
        )
        # Report files are human-readable output, not execution state. Only
        # fall back to them for tasks that predate the ledger: honouring a
        # report written by a *failed* run would suppress its retry forever.
        if not entry.get("last_status") and last is not None:
            last_success = last.timestamp()
        cooldown = _parse_cooldown(repeat)
        if last_success and (now_ts - last_success) < cooldown.total_seconds():
            continue

        budget = task.get("budget_seconds")
        if budget is not None and (type(budget) not in (int, float) or not 0 < budget <= 2**31):
            _logger.error("SKIP %s: budget_seconds must be a positive number within timer limits", tid)
            continue

        # 触发：分配 durable run identity + 独立 checkpoint session id
        started_at = _time.time()
        run_id = _new_run_id(tid, started_at)
        checkpoint_id = _run_checkpoint_session_id(run_id)
        report_path = _report_path(tid, now)
        prompt_text = task.get('prompt', '')
        _logger.info(f'TRIGGER {tid} (repeat={repeat}, schedule={sched}, '
                     f'last_run={last}, run={run_id})')
        previous_finished = float(entry.get("last_finished_at") or 0)
        attempts = int(entry.get("attempts") or 0) + 1
        waiting_epoch = int(entry.get("waiting_epoch") or 0)
        entry.clear()
        entry.update({
            "last_started_at": started_at,
            "last_finished_at": previous_finished,
            "last_status": "running",
            "attempts": attempts,
            "next_retry_at": 0.0,
            "run_id": run_id,
            "checkpoint_session_id": checkpoint_id,
            "report_path": report_path,
            "budget_seconds": budget,
            "project_id": str(task.get("project_id") or ""),
            "task_kind": str(task.get("task_kind") or task.get("kind") or ""),
            "owner_pid": os.getpid(),
            "owner_token": _PROCESS_TOKEN,
            "last_error": "",
            "waiting": {},
            "wait_id": "",
            "waiting_epoch": waiting_epoch,
        })
        run_registry.start(state, tid, entry, task)
        run = _state.ScheduledRun(
            _fresh_prompt(tid, report_path, prompt_text),
            kind="start",
            task_id=tid,
            run_id=run_id,
            checkpoint_session_id=checkpoint_id,
            report_path=report_path,
            project_id=str(task.get("project_id") or ""),
            task_kind=str(task.get("task_kind") or task.get("kind") or ""),
            expected_artifacts=(report_path,),
            budget_seconds=budget,
            child_registry_path=str(_state.child_registry_path(TASKS, run_id)),
        )
        return _commit_run_claim(state, run)

    return None
