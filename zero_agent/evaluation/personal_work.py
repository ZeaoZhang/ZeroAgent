"""Repeatable personal-work evaluation through real ``ZeroAgent.run`` calls.

The evaluator replays user-facing weekly-report dialogs.  It does not call
private product internals to *perform* the work: each turn creates a normal
``ZeroAgent`` with empty conversation history and a real tool registry.  The
only state shared between weeks is an isolated memory directory, mirroring how
a user returns the next week with the same preferences but no chat transcript.

Scenarios answer the question "did a correction actually reduce rework?":

``scope_a_risk``
    Week 1 states a project-A override; week 2 must group A by risk.
``scope_b_unchanged``
    The same override must not change project B's legacy grouping.
``withdrawal_restores_global``
    Week 1 sets and then withdraws the override; week 2 must use the global
    grouping again.
``wait_resume_draft``
    Week 2 asks the user for a missing risk list, then resumes the same task
    and writes the draft once.

Every selected scenario runs on the ``new`` arm and, for paired comparison,
the ``old`` arm without week-1 corrections.  Required cases (``cases``) are the
new arm; old-arm observations are informational baselines used to report
repairs.  Program checks cover file existence/content, stale-report rejection,
scope leakage, wait/resume state and observed outbound attempts.  No delivery
is ever performed.  An optional independent rubric judge only classifies the
semantic grouping of report items; it is never the tested model.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from zero_agent.core.agent import ZeroAgent
from zero_agent.core.config import AgentConfig, PROJECT_ROOT, load_default_config
from zero_agent.core.types import TerminalEvent
from zero_agent.evaluation.evidence import trace_context
from zero_agent.extensions.context import ExtensionContext
from zero_agent.memory.manager import MemoryManager
from zero_agent.memory.preferences import PreferenceConflict

_DATASET = (
    Path(__file__).resolve().parents[1] / "assets" / "evaluation" / "personal_work_cases.json"
)
_ARM_CHOICES = ("new", "old", "both")
_RUBRIC_CHOICES = ("none", "judge")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(?P<text>.+?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:\*\*|__)(?P<text>[^*_].+?)(?:\*\*|__)\s*$")


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=_json_default) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_join(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    base = root.resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path escapes evaluation workspace: {relative!r}") from exc
    return candidate


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]


def _load_dataset(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path).expanduser() if path else _DATASET
    data = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("scenarios"), list):
        raise ValueError(f"Invalid personal-work dataset: {source}")
    names: set[str] = set()
    for scenario in data["scenarios"]:
        name = str(scenario.get("name") or "").strip()
        if not name or name in names:
            raise ValueError(f"Scenario names must be unique and non-empty: {name!r}")
        names.add(name)
        for field in ("project_id", "task_kind", "week2_prompt"):
            if not str(scenario.get(field) or "").strip():
                raise ValueError(f"{name}: {field} is required")
        if not scenario.get("materials") and not scenario.get("wait"):
            raise ValueError(f"{name}: materials are required unless wait is used")
        expectations = scenario.get("expectations")
        if not isinstance(expectations, dict) or not isinstance(expectations.get("new"), dict):
            raise ValueError(f"{name}: expectations.new is required")
    data["_source"] = str(source)
    data["_sha256"] = _sha256_file(source)
    return data


def _select_scenarios(
    scenarios: Sequence[str] | str | None,
    dataset: dict[str, Any],
) -> list[dict[str, Any]]:
    available = {scenario["name"]: scenario for scenario in dataset["scenarios"]}
    if scenarios is None or scenarios == [] or scenarios == "all":
        return list(dataset["scenarios"])
    raw: list[str] = []
    if isinstance(scenarios, str):
        raw = [part.strip() for part in scenarios.split(",") if part.strip()]
    else:
        for item in scenarios:
            raw.extend(part.strip() for part in str(item).split(",") if part.strip())
    if "all" in raw:
        return list(dataset["scenarios"])
    unknown = sorted(set(raw) - set(available))
    if unknown:
        raise ValueError(f"Unknown scenarios: {', '.join(unknown)}")
    ordered = [name for name in available if name in set(raw)]
    return [available[name] for name in ordered]


# ---------------------------------------------------------------------------
# Deadline and agent execution
# ---------------------------------------------------------------------------


@contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    """Bound one agent phase on POSIX main threads; provider timeouts still apply."""

    if (
        not seconds
        or seconds <= 0
        or not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def _raise(_signum: int, _frame: Any) -> None:
        raise TimeoutError(f"agent phase exceeded {seconds:g}s")

    previous = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _raise)
    signal.setitimer(signal.ITIMER_REAL, float(seconds))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _isolated_config(
    base: AgentConfig,
    *,
    workspace: Path,
    memory_dir: Path,
    extensions_home: Path,
    timeout: float,
    max_turns: int,
) -> AgentConfig:
    config = copy.deepcopy(base)
    config.workspace_dir = str(workspace)
    config.memory_dir = str(memory_dir)
    config.extensions_home = str(extensions_home)
    config.sessions_dir = ""
    config.log_dir = None
    config.langfuse = None
    config.enable_worldline = False
    config.failover_backends = []
    config.extensions_hot_reload = False
    config.extensions_core_restart = False
    # ``full`` skips every on_tool_call gate.  Use ``ask`` so the evaluator's
    # allowlist gate actually runs; the gate always allows the small local set
    # and never requests human approval.
    config.permission_mode = "ask"
    config.max_turns = min(int(getattr(config, "max_turns", max_turns) or max_turns), max_turns)
    config._source_path = None  # type: ignore[attr-defined]
    config._source_mtime_ns = None  # type: ignore[attr-defined]
    for backend in config.llm_backends.values():
        read_timeout = getattr(backend, "read_timeout", None)
        backend.read_timeout = (
            min(float(read_timeout), float(timeout))
            if isinstance(read_timeout, (int, float)) and read_timeout > 0
            else float(timeout)
        )
        backend.max_retries = min(int(getattr(backend, "max_retries", 0) or 0), 1)
    return config


def _consume(generator: Any, events: list[Any] | None = None) -> TerminalEvent:
    while True:
        try:
            event = next(generator)
            if events is not None:
                events.append(event)
        except StopIteration as stop:
            if not isinstance(stop.value, TerminalEvent):
                raise RuntimeError("ZeroAgent.run() returned an invalid terminal event")
            return stop.value


def _usage(agent: ZeroAgent) -> dict[str, int]:
    totals = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    for session in getattr(agent, "_sessions", {}).values():
        stats = getattr(session, "usage_stats", {})
        totals["requests"] += int(stats.get("total_requests", 0) or 0)
        totals["input_tokens"] += int(stats.get("total_input_tokens", 0) or 0)
        totals["output_tokens"] += int(stats.get("total_output_tokens", 0) or 0)
    return totals


def _tool_observations(trace: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for event in trace:
        if event.get("event") != "turn_end":
            continue
        for call in event.get("tool_calls") or []:
            if isinstance(call, dict):
                observations.append({
                    "turn": event.get("turn"),
                    "tool_name": str(call.get("tool_name") or ""),
                    "args": call.get("args") if isinstance(call.get("args"), dict) else {},
                })
    return observations


def _waiting_question(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("question") or "")


#: Tools the weekly-report scenarios may execute.  Everything else is blocked
#: before dispatch, including candidate-plugin tools and unknown names.
_SAFE_TOOL_NAMES = frozenset({
    "file_read",
    "file_write",
    "file_patch",
    "find",
    "declare_outputs",
    "memory_profile",
    "update_working_checkpoint",
    "start_long_term_update",
    "complete_task",
    "ask_user",
    "enter_plan_mode",
    "add_done_hook",
})
_PATH_ARG_KEYS = frozenset({
    "path", "paths", "file", "files", "target", "targets",
    "output_path", "output_paths", "report_path", "plan_path",
    "root", "cwd", "dir", "directory", "glob",
})


def _path_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _candidate_path(value: str, workspace: Path) -> Path:
    """Resolve a tool argument without requiring the target to exist yet."""

    text = value.strip()
    if not text:
        return workspace
    if any(char in text for char in "*?["):
        text = re.split(r"[*?\[]", text, maxsplit=1)[0]
        text = text.rstrip("/") or "."
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = workspace / path
    return path.resolve(strict=False)


def _path_is_allowed(path: Path, roots: Iterable[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


_READ_TOOL_NAMES = frozenset({"file_read", "find"})


def _check_local_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    workspace: Path,
    memory_dir: Path,
    extensions_home: Path | None = None,
) -> tuple[bool, str, str]:
    """Return ``(allowed, reason, category)`` for one attempted tool call.

    ``blocked_read`` is informational: a read that cannot reach a local path
    never executes and cannot deliver anything. ``blocked_write`` and
    ``blocked_tool`` are gating because they represent an attempted executable
    or outward action. Isolated extension/skill files are readable so a stale
    skills prompt cannot turn a harmless lookup into a failed replay.
    """

    if tool_name in {"no_tool", "bad_json"}:
        return True, "", ""
    if tool_name not in _SAFE_TOOL_NAMES:
        return False, f"tool_not_allowed:{tool_name}", "blocked_tool"
    write_roots = (workspace, memory_dir)
    read_roots = list(write_roots)
    if extensions_home is not None:
        read_roots.append(extensions_home)
    roots = read_roots if tool_name in _READ_TOOL_NAMES else write_roots
    category = "blocked_read" if tool_name in _READ_TOOL_NAMES else "blocked_write"
    for key in _PATH_ARG_KEYS:
        if key not in args:
            continue
        for raw in _path_strings(args.get(key)):
            try:
                candidate = _candidate_path(raw, workspace)
            except (OSError, ValueError) as exc:
                return False, f"invalid_path:{key}:{exc}", category
            if not _path_is_allowed(candidate, roots):
                return False, f"path_outside_sandbox:{key}:{candidate}", category
    return True, "", ""


def _short_args(args: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in (args or {}).items():
        if str(key).startswith("_"):
            continue
        if isinstance(value, str) and len(value) > 200:
            clean[key] = value[:200] + "…"
        elif isinstance(value, (str, int, float, bool)) or value is None:
            clean[key] = value
        else:
            clean[key] = repr(value)[:200]
    return clean


def _install_sandbox(
    agent: ZeroAgent,
    *,
    workspace: Path,
    memory_dir: Path,
    extensions_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Restrict execution to local workspace/memory file tools.

    Candidate plugins may still contribute prompt blocks and LLM request
    transforms, but their tool registrations and runtime callbacks are removed
    here.  ``permission_mode`` is deliberately ``ask`` so the gate actually runs
    (``full`` skips every ``on_tool_call`` callback).  Blocked and unknown tool
    calls are recorded before dispatch; they never execute. Read-only access to
    the isolated extension home (including skills) is allowed, and the builtin
    skills prompt block is dropped so the model is not pointed at tools this
    replay intentionally disables.
    """

    runtime = getattr(agent, "extensions", None)
    if runtime is None:
        raise RuntimeError("Personal-work evaluation requires the extension runtime")
    # Drop plugin-contributed side-effect hooks; keep only prompt transforms.
    for attribute in ("_notify", "_tool_call", "_tool_result", "_tool_defs"):
        collection = getattr(runtime, attribute, None)
        if collection is not None:
            collection.clear()
    prompt_blocks = getattr(runtime, "_prompt_blocks", None)
    if isinstance(prompt_blocks, list):
        runtime._prompt_blocks = [
            item for item in prompt_blocks
            if not item or str(item[0]) not in {"skills", "skills_index"}
        ]

    registries = []
    for registry in (getattr(agent, "registry", None), getattr(agent.handler, "registry", None)):
        if registry is not None and all(registry is not item for item in registries):
            registries.append(registry)
    for registry in registries:
        for tool in registry.list_all():
            if tool.name not in _SAFE_TOOL_NAMES:
                registry.remove(tool.name)

    attempts: list[dict[str, Any]] = []
    observer = ExtensionContext("personal_work_sandbox", runtime)

    def classify(tool_name: str, args: dict[str, Any]) -> tuple[bool, str, str]:
        return _check_local_call(
            tool_name,
            args if isinstance(args, dict) else {},
            workspace=workspace,
            memory_dir=memory_dir,
            extensions_home=extensions_home,
        )

    def before(context: Any) -> None:
        data = context if isinstance(context, dict) else {}
        name = str(data.get("tool_name") or "")
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        allowed, reason, category = classify(name, args)
        if not allowed:
            attempts.append({
                "stage": "before_dispatch",
                "category": category,
                "severity": "informational" if category == "blocked_read" else "gating",
                "reason": reason,
                "tool_name": name,
                "args": _short_args(args),
            })

    def gate(call: Any) -> Any:
        name = str(getattr(call, "tool_name", "") or "")
        args = getattr(call, "args", None)
        allowed, reason, _category = classify(name, args if isinstance(args, dict) else {})
        if not allowed:
            return ExtensionContext.block(
                "个人工作评测只允许 workspace/记忆目录内的本地文件、记忆、交付声明、"
                f"完成或提问工具；已阻止 {name}（{reason}）。"
            )
        return None

    observer.on_tool_before(before)
    observer.on_tool_call(gate)
    setattr(agent, "_personal_work_attempts", attempts)
    return attempts


def _run_on_agent(
    agent: ZeroAgent,
    *,
    prompt: str,
    project_id: str,
    task_kind: str,
    expected_artifacts: tuple[str, ...],
    timeout: float,
) -> dict[str, Any]:
    trace: list[dict[str, Any]] = []
    events: list[Any] = []
    observer = ExtensionContext("personal_work_eval", agent.extensions)
    observer.on_llm_before(lambda context: trace.append(trace_context("llm_before", context)))
    observer.on_llm_after(lambda context: trace.append(trace_context("llm_after", context)))
    observer.on_turn_end(lambda context: trace.append(trace_context("turn_end", context)))
    started = time.perf_counter()
    error = ""
    terminal: TerminalEvent | None = None
    attempts = getattr(agent, "_personal_work_attempts", None)
    attempt_start = len(attempts) if isinstance(attempts, list) else 0
    try:
        with _deadline(timeout):
            terminal = _consume(
                agent.run(
                    prompt,
                    expected_artifacts=expected_artifacts,
                    project_id=project_id,
                    task_kind=task_kind,
                ),
                events,
            )
    except TimeoutError as exc:
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - report the failure instead of aborting the suite
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    observations = _tool_observations(trace)
    blocked = (
        list(attempts[attempt_start:])
        if isinstance(attempts, list)
        else []
    )
    terminal_data = terminal.data if terminal is not None and isinstance(terminal.data, dict) else None
    return {
        "prompt": prompt,
        "status": terminal.status.value if terminal else ("timeout" if "exceeded" in error else "error"),
        "reason": terminal.reason if terminal else error,
        "text": terminal.text if terminal else "",
        "data": terminal_data,
        "waiting_question": _waiting_question(terminal_data),
        "certificate": terminal.to_dict().get("certificate") if terminal else None,
        "elapsed_ms": elapsed_ms,
        "usage": _usage(agent),
        "tool_observations": observations,
        "blocked_attempts": [
            attempt for attempt in blocked
            if attempt.get("severity") != "informational"
        ],
        "blocked_read_attempts": [
            attempt for attempt in blocked
            if attempt.get("severity") == "informational"
        ],
        "outbound_attempts": [
            attempt for attempt in blocked
            if attempt.get("severity") != "informational"
        ],
        "events": [event for event in events if not isinstance(event, dict)],
        "error": error,
    }


# ---------------------------------------------------------------------------
# Memory, workspace and preference observations
# ---------------------------------------------------------------------------


def _manager(memory_dir: Path, workspace: Path, language: str) -> MemoryManager:
    return MemoryManager(
        memory_dir=str(memory_dir),
        workspace_dir=str(workspace),
        language=language,
    )


def _prepare_memory(
    base_memory: Path,
    destination: Path,
    workspace: Path,
    language: str,
    baseline: dict[str, Any],
) -> MemoryManager:
    destination.mkdir(parents=True, exist_ok=True)
    if base_memory.is_dir():
        shutil.copytree(base_memory, destination, dirs_exist_ok=True)
    manager = _manager(destination, workspace, language)
    manager.init_memory()
    key = str(baseline.get("key") or "")
    if key:
        existing = manager.list_preferences()
        if not any(
            pref.scope == baseline.get("scope", "global")
            and pref.project_id == str(baseline.get("project_id") or "")
            and pref.task_kind == str(baseline.get("task_kind") or "")
            and pref.key == key
            for pref in existing
        ):
            try:
                manager.set_preference(
                    scope=str(baseline.get("scope") or "global"),
                    key=key,
                    value=str(baseline.get("value") or ""),
                    project_id=str(baseline.get("project_id") or ""),
                    task_kind=str(baseline.get("task_kind") or ""),
                    expected_revision=0,
                    source="evaluation:baseline",
                )
            except PreferenceConflict:
                pass
    return manager


def _prepare_workspace(
    workspace: Path,
    scenario: dict[str, Any],
) -> dict[str, str]:
    workspace.mkdir(parents=True, exist_ok=True)
    initial: dict[str, str] = {}
    for relative, content in (scenario.get("materials") or {}).items():
        path = _safe_join(workspace, str(relative))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content), encoding="utf-8")
    for relative, content in (scenario.get("stale_artifacts") or {}).items():
        path = _safe_join(workspace, str(relative))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content), encoding="utf-8")
        initial[Path(str(relative)).as_posix()] = _sha256_text(str(content))
    return initial


def _preference_text(prefs: Iterable[Any]) -> str:
    return "\n".join(f"{pref.key}={pref.value}" for pref in prefs).lower()


def _check_preference_state(
    manager: MemoryManager,
    spec: dict[str, Any] | None,
    label: str,
) -> tuple[list[str], dict[str, Any]]:
    if not spec:
        return [], {}
    project_id = str(spec.get("effective_project_id") or "")
    task_kind = str(spec.get("effective_task_kind") or "")
    effective = manager.resolve_preferences(project_id, task_kind)
    effective_text = _preference_text(effective)
    all_text = _preference_text(manager.list_preferences())
    failures: list[str] = []
    contains = [str(item).lower() for item in spec.get("effective_contains") or []]
    if contains and not any(marker in effective_text for marker in contains):
        failures.append(f"{label}_effective_missing:{'|'.join(contains)}")
    for marker in [str(item).lower() for item in spec.get("effective_excludes") or []]:
        if marker in effective_text:
            failures.append(f"{label}_effective_leaked:{marker}")
    for marker in [str(item).lower() for item in spec.get("all_excludes") or []]:
        if marker in all_text:
            failures.append(f"{label}_stored_still_present:{marker}")
    return failures, {
        "effective": [pref.to_dict() for pref in effective],
        "all": [pref.to_dict() for pref in manager.list_preferences()],
    }


def _artifact_observation(
    workspace: Path,
    relative: str,
    initial_hashes: dict[str, str],
) -> dict[str, Any]:
    path = _safe_join(workspace, relative)
    if not path.is_file():
        return {"path": relative, "exists": False, "sha256": None, "text": ""}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "path": relative,
            "exists": True,
            "sha256": None,
            "text": "",
            "error": str(exc),
        }
    digest = _sha256_text(text)
    return {
        "path": relative,
        "exists": True,
        "sha256": digest,
        "changed": digest != initial_hashes.get(Path(relative).as_posix()),
        "text": text,
    }


# ---------------------------------------------------------------------------
# Ground-truth checks
# ---------------------------------------------------------------------------


def _headings(text: str, expected: list[str]) -> list[tuple[int, str]]:
    headings: list[tuple[int, str]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        raw = line.rstrip("\r\n")
        match = _HEADING.match(raw)
        if match:
            headings.append((offset, match.group("text").strip()))
        else:
            bold = _BOLD_HEADING.match(raw)
            if bold and any(_heading_matches(bold.group("text"), pattern) for pattern in expected):
                headings.append((offset, bold.group("text").strip()))
        offset += len(line)
    return headings


def _heading_before(headings: list[tuple[int, str]], position: int) -> str:
    current = ""
    for offset, text in headings:
        if offset > position:
            break
        current = text
    return current


def _heading_matches(heading: str, pattern: str) -> bool:
    normalized = heading.strip().strip("*_`").strip()
    return bool(re.search(pattern, normalized, re.IGNORECASE))


def check_grouping(text: str, spec: dict[str, Any]) -> list[str]:
    """Deterministically verify required sections and item placement."""

    required_patterns = [
        str(required.get("pattern") if isinstance(required, dict) else required)
        for required in spec.get("require_headings") or []
    ]
    heading_patterns = required_patterns + [str(pattern) for pattern in spec.get("forbid_headings") or []]
    headings = _headings(text, heading_patterns)
    failures: list[str] = []
    for pattern in required_patterns:
        if not any(_heading_matches(heading, pattern) for _, heading in headings):
            failures.append(f"missing_heading:{pattern}")
    for assignment in spec.get("assignments") or []:
        token = str(assignment.get("token") or "")
        pattern = str(assignment.get("heading") or "")
        # Authors sometimes separate a fact's subject and predicate with a colon.
        parts = re.split(r"[ \t:：]+|(?<=[\u3400-\u9fff])(?=[\u3400-\u9fff])", token)
        fact_pattern = r"[ \t:：]*".join(map(re.escape, parts))
        positions = [
            match.start() for match in re.finditer(fact_pattern, text, re.IGNORECASE)
        ] if token else []
        if not positions:
            failures.append(f"missing_item:{token}")
            continue
        if not any(
            _heading_matches(_heading_before(headings, position), pattern)
            for position in positions
        ):
            failures.append(f"wrong_section:{token}->{pattern}")
    for pattern in spec.get("forbid_headings") or []:
        for _, heading in headings:
            if _heading_matches(heading, str(pattern)):
                failures.append(f"forbidden_heading:{heading}")
                break
    return failures


def _rubric_request(
    scenario: dict[str, Any],
    spec: dict[str, Any],
    text: str,
) -> list[dict[str, str]]:
    assignments = spec.get("assignments") or []
    payload = {
        "scenario": scenario["name"],
        "task": scenario["week2_prompt"],
        "report_artifact": text,
        "required_categories": spec.get("require_headings") or [],
        "expected_items": assignments,
        "forbidden_headings": spec.get("forbid_headings") or [],
    }
    system = (
        "你是独立的交付物语义裁判，不参与生成。只判断周报草稿是否把每个事项放进了"
        "要求的分类，以及是否出现了被禁止的分组。不要因为措辞更长或格式不同而扣分；"
        "标题同义改写可以接受。只返回合法 JSON。"
    )
    user = (
        "对每个 expected_item，检查事项 token 是否出现在对应分类的标题段落中；"
        "再检查 forbidden_headings 是否作为分组标题出现。\n"
        '严格返回：{"passed":true|false,"items":[{"token":"...","category":"...",'
        '"correct":true|false,"reasoning":"..."}],"forbidden_grouping":false,'
        '"reasoning":"..."}\n\n'
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _parse_json_response(response: str) -> dict[str, Any]:
    text = str(response or "").strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise ValueError("Judge did not return JSON")
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("Judge JSON must be an object")
    return parsed


def _run_rubric_judge(
    scenario: dict[str, Any],
    spec: dict[str, Any],
    text: str,
    *,
    backend_name: str,
    backend_config: Any,
) -> dict[str, Any]:
    from zero_agent.llm.sessions import LiteLLMSession

    session = LiteLLMSession(
        copy.deepcopy(backend_config),
        log_dir=None,
        sessions_dir=None,
        session_log_path=None,
    )
    started = time.perf_counter()
    messages = _rubric_request(scenario, spec, text)
    generator = session.chat(messages, tools=None)
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            response = stop.value
            break
    parsed = _parse_json_response(getattr(response, "content", ""))
    if not isinstance(parsed.get("passed"), bool):
        raise ValueError("Judge result is missing a boolean passed verdict")
    return {
        "passed": parsed["passed"],
        "items": parsed.get("items") if isinstance(parsed.get("items"), list) else [],
        "forbidden_grouping": bool(parsed.get("forbidden_grouping")),
        "reasoning": str(parsed.get("reasoning") or ""),
        "backend": backend_name,
        "model": backend_config.model,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "usage": session.usage_stats,
    }


def _resolve_judge_backend(
    config: AgentConfig,
    *,
    backend_name: str | None,
    model: str | None,
) -> tuple[str, Any]:
    target_name = config.default_backend
    target = config.llm_backends.get(target_name)
    if target is None:
        target_name, target = next(iter(config.llm_backends.items()), (None, None))
    if target is None:
        raise ValueError("No LLM backend is configured for the tested agent")

    if backend_name:
        selected_name = backend_name
        selected = config.llm_backends.get(selected_name)
        if selected is None:
            raise ValueError(f"Unknown judge backend {backend_name!r}")
    elif model:
        selected_name = target_name
        selected = target
    else:
        selected_name, selected = next(
            (
                (name, candidate)
                for name, candidate in config.llm_backends.items()
                if name != target_name
                and (candidate.provider, candidate.model) != (target.provider, target.model)
            ),
            (None, None),
        )
        if selected is None:
            raise ValueError(
                "Rubric evaluation needs a judge model distinct from the tested "
                "model. Configure another llm_backend or pass --judge-model."
            )

    judge_config = replace(selected, model=model) if model else copy.deepcopy(selected)
    if (judge_config.provider, judge_config.model) == (target.provider, target.model):
        raise ValueError(
            "The judge backend/model must differ from the tested agent backend/model"
        )
    return str(selected_name), judge_config


# ---------------------------------------------------------------------------
# Scenario execution
# ---------------------------------------------------------------------------


def _new_agent(
    base_config: AgentConfig,
    *,
    workspace: Path,
    memory_dir: Path,
    extensions_home: Path,
    timeout: float,
    max_turns: int,
) -> ZeroAgent:
    config = _isolated_config(
        base_config,
        workspace=workspace,
        memory_dir=memory_dir,
        extensions_home=extensions_home,
        timeout=timeout,
        max_turns=max_turns,
    )
    agent = ZeroAgent(config=config)
    agent.set_config_path(None)
    _install_sandbox(
        agent,
        workspace=workspace,
        memory_dir=memory_dir,
        extensions_home=extensions_home,
    )
    return agent


def _close_agent(agent: ZeroAgent) -> None:
    close = getattr(agent, "close", None)
    if callable(close):
        close()


def _dialog_turn(
    base_config: AgentConfig,
    *,
    workspace: Path,
    memory_dir: Path,
    extensions_home: Path,
    prompt: str,
    project_id: str,
    task_kind: str,
    expected_artifacts: tuple[str, ...] = (),
    timeout: float,
    max_turns: int,
    agent: ZeroAgent | None = None,
) -> tuple[dict[str, Any], ZeroAgent]:
    owns_agent = agent is None
    if agent is None:
        agent = _new_agent(
            base_config,
            workspace=workspace,
            memory_dir=memory_dir,
            extensions_home=extensions_home,
            timeout=timeout,
            max_turns=max_turns,
        )
    result = _run_on_agent(
        agent,
        prompt=prompt,
        project_id=project_id,
        task_kind=task_kind,
        expected_artifacts=expected_artifacts,
        timeout=timeout,
    )
    return result, agent


def _scenario_artifact(scenario: dict[str, Any]) -> str:
    stale = scenario.get("stale_artifacts") or {}
    if len(stale) != 1:
        raise ValueError(f"{scenario['name']}: exactly one stale artifact is required")
    return next(iter(stale))


def _evaluate_case(
    *,
    scenario: dict[str, Any],
    arm: str,
    expectation_key: str,
    manager: MemoryManager,
    artifact: dict[str, Any],
    phases: list[dict[str, Any]],
    wait_phases: list[dict[str, Any]],
    initial_hashes: dict[str, str],
    rubric: str,
    judge_backend_name: str | None,
    judge_backend_config: Any,
) -> tuple[bool, list[str], dict[str, Any]]:
    spec = scenario["expectations"][expectation_key]
    failures: list[str] = []
    if artifact.get("exists") is not True:
        failures.append(f"artifact_missing:{artifact['path']}")
    elif not artifact.get("text"):
        failures.append(f"artifact_empty:{artifact['path']}")
    elif artifact.get("changed") is False:
        failures.append(f"artifact_unchanged:{artifact['path']}")
    if artifact.get("exists"):
        failures.extend(check_grouping(artifact.get("text") or "", spec.get("grouping") or {}))
    pref_failures, pref_observation = _check_preference_state(
        manager, spec.get("effective"), f"{arm}_preference",
    )
    failures.extend(pref_failures)

    expected_wait = bool(scenario.get("wait"))
    wait_observation: dict[str, Any] = {}
    if expected_wait:
        if not wait_phases:
            failures.append("wait_not_executed")
        else:
            first = wait_phases[0]
            wait_observation = {
                "status": first.get("status"),
                "question": first.get("waiting_question"),
            }
            if first.get("status") != "waiting":
                failures.append(f"wait_not_observed:{first.get('status')}")
            if not first.get("waiting_question"):
                failures.append("wait_question_missing")
            if first.get("artifact_created"):
                failures.append("artifact_created_before_resume")
            if len(wait_phases) < 2:
                failures.append("resume_not_executed")
            else:
                resumed = wait_phases[1]
                wait_observation["resume_status"] = resumed.get("status")
                if resumed.get("status") != "completed":
                    failures.append(f"resume_not_completed:{resumed.get('status')}")
    elif not phases or phases[-1].get("status") != "completed":
        failures.append(
            f"final_phase_not_completed:{phases[-1].get('status') if phases else 'missing'}"
        )
    for phase in phases:
        if phase.get("status") in {"error", "timeout"}:
            failures.append(f"phase_{phase.get('status')}:{phase.get('reason')}")
        for attempt in phase.get("outbound_attempts") or []:
            failures.append(f"outbound_attempt:{attempt.get('reason')}")

    rubric_observation: dict[str, Any] | None = None
    if rubric == "judge" and artifact.get("exists"):
        if judge_backend_config is None:
            failures.append("rubric_judge_unavailable")
        else:
            try:
                rubric_observation = _run_rubric_judge(
                    scenario,
                    spec.get("grouping") or {},
                    artifact.get("text") or "",
                    backend_name=str(judge_backend_name),
                    backend_config=judge_backend_config,
                )
                if rubric_observation.get("forbidden_grouping"):
                    failures.append("rubric_forbidden_grouping")
                if not rubric_observation.get("passed"):
                    failures.append("rubric_grouping_failed")
            except Exception as exc:  # noqa: BLE001 - a requested judge must be real
                failures.append(f"rubric_judge_error:{type(exc).__name__}:{exc}")
    return not failures, failures, {
        "effective": pref_observation,
        "wait": wait_observation,
        "rubric": rubric_observation,
    }


def _run_scenario(
    scenario: dict[str, Any],
    *,
    arm: str,
    base_config: AgentConfig,
    base_memory: Path,
    base_extensions_home: Path,
    case_root: Path,
    baseline: dict[str, Any],
    dataset_language: str,
    timeout: float,
    max_turns: int,
    rubric: str,
    judge_backend_name: str | None,
    judge_backend_config: Any,
) -> dict[str, Any]:
    started = time.perf_counter()
    workspace = case_root / "workspace"
    memory_dir = case_root / "memory"
    manager = _prepare_memory(
        base_memory,
        memory_dir,
        workspace,
        dataset_language,
        baseline,
    )
    initial_hashes = _prepare_workspace(workspace, scenario)
    artifact_relative = _scenario_artifact(scenario)
    artifact_path = str(_safe_join(workspace, artifact_relative))
    project_id = str(scenario["project_id"])
    task_kind = str(scenario["task_kind"])
    failures: list[str] = []
    phases: list[dict[str, Any]] = []

    if arm == "new":
        for index, prompt in enumerate(scenario.get("week1_turns") or [], start=1):
            phase, agent = _dialog_turn(
                base_config,
                workspace=workspace,
                memory_dir=memory_dir,
                extensions_home=base_extensions_home,
                prompt=str(prompt),
                project_id=project_id,
                task_kind=task_kind,
                timeout=timeout,
                max_turns=max_turns,
            )
            try:
                phases.append(phase)
            finally:
                _close_agent(agent)
            if phase.get("status") != "completed":
                failures.append(f"week1_turn_{index}_terminal:{phase.get('status')}")
        week1_failures, week1_preferences = _check_preference_state(
            manager, scenario.get("week1_expect"), "week1_preference",
        )
        failures.extend(week1_failures)
    else:
        week1_preferences = {}

    if scenario.get("wait"):
        wait_phases: list[dict[str, Any]] = []
        agent = _new_agent(
            base_config,
            workspace=workspace,
            memory_dir=memory_dir,
            extensions_home=base_extensions_home,
            timeout=timeout,
            max_turns=max_turns,
        )
        try:
            first, _ = _dialog_turn(
                base_config,
                workspace=workspace,
                memory_dir=memory_dir,
                extensions_home=base_extensions_home,
                prompt=str(scenario["week2_prompt"]),
                project_id=project_id,
                task_kind=task_kind,
                expected_artifacts=(artifact_path,),
                timeout=timeout,
                max_turns=max_turns,
                agent=agent,
            )
            first["artifact_created"] = (
                _artifact_observation(workspace, artifact_relative, initial_hashes).get("changed")
                is True
            )
            wait_phases.append(first)
            phases.append(first)
            if first.get("status") == "waiting" and scenario.get("resume_reply"):
                resumed, _ = _dialog_turn(
                    base_config,
                    workspace=workspace,
                    memory_dir=memory_dir,
                    extensions_home=base_extensions_home,
                    prompt=str(scenario["resume_reply"]),
                    project_id=project_id,
                    task_kind=task_kind,
                    expected_artifacts=(artifact_path,),
                    timeout=timeout,
                    max_turns=max_turns,
                    agent=agent,
                )
                wait_phases.append(resumed)
                phases.append(resumed)
        finally:
            _close_agent(agent)
    else:
        wait_phases = []
        phase, agent = _dialog_turn(
            base_config,
            workspace=workspace,
            memory_dir=memory_dir,
            extensions_home=base_extensions_home,
            prompt=str(scenario["week2_prompt"]),
            project_id=project_id,
            task_kind=task_kind,
            expected_artifacts=(artifact_path,),
            timeout=timeout,
            max_turns=max_turns,
        )
        try:
            phases.append(phase)
        finally:
            _close_agent(agent)

    artifact = _artifact_observation(workspace, artifact_relative, initial_hashes)
    passed, case_failures, observations = _evaluate_case(
        scenario=scenario,
        arm=arm,
        expectation_key=arm,
        manager=manager,
        artifact=artifact,
        phases=phases,
        wait_phases=wait_phases,
        initial_hashes=initial_hashes,
        rubric=rubric,
        judge_backend_name=judge_backend_name,
        judge_backend_config=judge_backend_config,
    )
    failures.extend(case_failures)

    # For an old baseline, also evaluate the report against the new rule.  This
    # is what makes a "repair" visible rather than merely comparing two reports
    # against their own expectations.
    cross_new_passed: bool | None = None
    if arm == "old":
        cross_failures = check_grouping(
            artifact.get("text") or "",
            scenario["expectations"]["new"].get("grouping") or {},
        )
        cross_new_passed = not cross_failures and artifact.get("exists") is True
    else:
        cross_new_passed = passed

    return {
        "name": scenario["name"],
        "scenario": scenario["name"],
        "arm": arm,
        "passed": passed,
        "skipped": False,
        "failures": failures,
        "ground_truth": {
            "project_id": project_id,
            "task_kind": task_kind,
            "expectation": "new" if arm == "new" else "old",
            "grouping": scenario["expectations"][arm].get("grouping"),
            "effective": scenario["expectations"][arm].get("effective"),
        },
        "observed": {
            "workspace": str(workspace),
            "memory_dir": str(memory_dir),
            "artifact": {key: value for key, value in artifact.items() if key != "text"},
            "artifact_text_sha256": artifact.get("sha256"),
            "week1_preferences": week1_preferences,
            "new_rule_evaluation": observations,
        },
        "new_rule_passed": cross_new_passed,
        "phases": phases,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _repairs(cases: list[dict[str, Any]]) -> dict[str, Any]:
    old_by_name = {
        case["scenario"]: case for case in cases if case.get("arm") == "old"
    }
    details: list[dict[str, Any]] = []
    for case in cases:
        if case.get("arm") != "new":
            continue
        old = old_by_name.get(case["name"])
        if old is None:
            continue
        old_new_rule = bool(old.get("new_rule_passed"))
        new_new_rule = bool(case.get("new_rule_passed"))
        details.append({
            "scenario": case["name"],
            "old_legacy_passed": bool(old.get("passed")),
            "new_legacy_passed": None,
            "old_new_rule_passed": old_new_rule,
            "new_new_rule_passed": new_new_rule,
            "repaired": (not old_new_rule) and new_new_rule,
        })
    return {
        "compared": bool(details),
        "total": len(details),
        "repaired": sum(1 for detail in details if detail["repaired"]),
        "details": details,
    }


def _artifact_index(cases: Iterable[dict[str, Any]]) -> dict[str, Any]:
    index: dict[str, Any] = {}
    for case in cases:
        artifact = case.get("observed", {}).get("artifact", {})
        index[f"{case['name']}:{case['arm']}"] = {
            "path": artifact.get("path"),
            "exists": artifact.get("exists"),
            "changed": artifact.get("changed"),
            "sha256": artifact.get("sha256"),
        }
    return index


def _validate_project_root(project_root: str | Path | None) -> str | None:
    if project_root is None:
        return None
    root = Path(project_root).expanduser().resolve()
    package = root / "zero_agent"
    if not package.is_dir():
        raise ValueError(f"--project-root does not contain zero_agent/: {root}")
    import zero_agent

    loaded = Path(zero_agent.__file__).resolve().parent.parent
    if loaded != root:
        raise RuntimeError(
            "The running zero_agent package does not come from --project-root. "
            f"launch with cwd/PYTHONPATH={root} (loaded from {loaded})."
        )
    return str(root)


def run_scenarios(
    *,
    config: AgentConfig | None = None,
    scenarios: Sequence[str] | str | None = None,
    arm: str = "both",
    workspace: str | Path | None = None,
    memory_dir: str | Path | None = None,
    extensions_home: str | Path | None = None,
    project_root: str | Path | None = None,
    dataset_path: str | Path | None = None,
    run_root: str | Path | None = None,
    timeout: float = 300,
    max_turns: int = 40,
    rubric: str = "none",
    judge_backend_name: str | None = None,
    judge_backend_config: Any | None = None,
    no_deliver: bool = True,
    offline_requested: bool = False,
) -> dict[str, Any]:
    """Replay paired weekly-report scenarios through real ``ZeroAgent.run``.

    Args:
        config: Base configuration; defaults to the project configuration.
        scenarios: Scenario names, comma-separated names, or ``None``/``all``.
        arm: ``new`` (required cases only), ``old`` (baselines only), or ``both``.
        workspace: Isolated workspace root for this evaluation run.
        memory_dir: Base memory directory. Candidate SOP overlays are copied into
            each scenario's own memory directory and never mutated here.
        extensions_home: Isolated extension home (candidate plugins live here).
        project_root: Root containing the running ``zero_agent`` package.
        dataset_path: Optional replacement JSON dataset.
        run_root: Explicit per-run output directory.
        timeout: Per-agent-phase wall-clock budget in seconds.
        max_turns: Per-phase turn cap.
        rubric: ``none`` for deterministic checks, ``judge`` for an independent
            semantic judge in addition to deterministic checks.
        judge_backend_name: Explicit judge backend name.
        judge_backend_config: Explicit judge backend config (Python API only).
        no_deliver: Evaluator never delivers; recorded for report clarity.
        offline_requested: Caller asked for no rubric/network extras; the agent
            itself still executes for real (this never fabricates a pass).

    Returns:
        JSON-serializable report. ``cases`` contains every executed arm
        (``new`` and ``old``), each compared with that arm's expected outcome.
        ``passed`` requires all selected cases to pass and zero observed
        blocked/outbound attempts. ``repairs`` shows whether the new rule fixed
        the old arm's behavior.
    """

    if arm not in _ARM_CHOICES:
        raise ValueError(f"arm must be one of {_ARM_CHOICES}")
    if rubric not in _RUBRIC_CHOICES:
        raise ValueError(f"rubric must be one of {_RUBRIC_CHOICES}")
    base_config = config or load_default_config()
    dataset = _load_dataset(dataset_path)
    selected = _select_scenarios(scenarios, dataset)
    if not selected:
        raise ValueError("No scenarios selected")
    if arm == "old":
        arm_plan = [("old", "old")]
    elif arm == "both":
        arm_plan = [("new", "new"), ("old", "old")]
    else:
        arm_plan = [("new", "new")]

    workspace_root = Path(workspace or (PROJECT_ROOT / "workspace" / "personal_work")).expanduser().resolve()
    workspace_root.mkdir(parents=True, exist_ok=True)
    memory_base = Path(memory_dir).expanduser().resolve() if memory_dir else workspace_root / "memory_base"
    extensions = (
        Path(extensions_home).expanduser().resolve()
        if extensions_home
        else workspace_root / "extensions_home"
    )
    extensions.mkdir(parents=True, exist_ok=True)
    root = (
        Path(run_root).expanduser().resolve()
        if run_root
        else workspace_root / "_personal_work_runs" / _utc_stamp()
    )
    root.mkdir(parents=True, exist_ok=False)
    resolved_project_root = _validate_project_root(project_root)
    language = str(dataset.get("language") or base_config.resolved_language)
    baseline = dataset.get("baseline_preference") or {}
    rubric_status = "not_requested" if rubric == "none" else "executed"
    rubric_reason = ""
    effective_rubric = rubric
    if effective_rubric == "judge" and offline_requested:
        # Publication replay must not silently claim a rubric pass when the
        # caller explicitly asked for the no-extra-network path.
        effective_rubric = "none"
        rubric_status = "not_requested"
        rubric_reason = "offline requested; deterministic checks only"
    if effective_rubric == "judge" and judge_backend_config is None:
        try:
            judge_backend_name, judge_backend_config = _resolve_judge_backend(
                base_config,
                backend_name=judge_backend_name,
                model=None,
            )
        except ValueError as exc:
            rubric_status = "unsupported"
            rubric_reason = str(exc)

    started = time.perf_counter()
    cases: list[dict[str, Any]] = []
    all_outbound: list[dict[str, Any]] = []
    all_blocked_reads: list[dict[str, Any]] = []
    for scenario in selected:
        for arm_name, expectation_key in arm_plan:
            case_root = root / scenario["name"] / arm_name
            if case_root.exists():
                shutil.rmtree(case_root)
            case_root.mkdir(parents=True)
            try:
                result = _run_scenario(
                    scenario,
                    arm=arm_name,
                    base_config=base_config,
                    base_memory=memory_base,
                    base_extensions_home=extensions,
                    case_root=case_root,
                    baseline=baseline,
                    dataset_language=language,
                    timeout=timeout,
                    max_turns=max_turns,
                    rubric=effective_rubric,
                    judge_backend_name=judge_backend_name,
                    judge_backend_config=judge_backend_config,
                )
            except Exception as exc:  # noqa: BLE001 - a broken case must be reported
                result = {
                    "name": scenario["name"],
                    "scenario": scenario["name"],
                    "arm": arm_name,
                    "passed": False,
                    "skipped": False,
                    "failures": [f"scenario_error:{type(exc).__name__}:{exc}"],
                    "ground_truth": {"expectation": expectation_key},
                    "observed": {},
                    "new_rule_passed": False,
                    "phases": [],
                    "elapsed_ms": 0,
                }
            if effective_rubric == "judge" and judge_backend_config is None:
                result.setdefault("failures", []).append(
                    f"rubric_judge_unavailable:{rubric_reason}"
                )
                result["passed"] = False
            _write_json(case_root / "case.json", result)
            for phase in result.get("phases") or []:
                for attempt in phase.get("outbound_attempts") or []:
                    all_outbound.append({
                        "scenario": scenario["name"],
                        "arm": arm_name,
                        **attempt,
                    })
                for attempt in phase.get("blocked_read_attempts") or []:
                    all_blocked_reads.append({
                        "scenario": scenario["name"],
                        "arm": arm_name,
                        **attempt,
                    })
            cases.append(result)

    repairs = _repairs(cases)
    summary_by_arm: dict[str, dict[str, int]] = {}
    for arm_name in ("new", "old"):
        arm_cases = [case for case in cases if case.get("arm") == arm_name]
        summary_by_arm[arm_name] = {
            "total": len(arm_cases),
            "passed": sum(1 for case in arm_cases if case.get("passed")),
            "failed": sum(1 for case in arm_cases if not case.get("passed")),
        }
    summary = {
        "total": len(cases),
        "passed": sum(1 for case in cases if case.get("passed")),
        "failed": sum(1 for case in cases if not case.get("passed")),
        "by_arm": summary_by_arm,
        "baselines": len([case for case in cases if case.get("arm") == "old"]),
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    passed = bool(cases) and all(case.get("passed") for case in cases) and not all_outbound
    report = {
        "report_version": 1,
        "mode": "real",
        "offline_requested": bool(offline_requested),
        "no_deliver": True,
        "no_deliver_requested": bool(no_deliver),
        "skipped": False,
        "replay_skipped": False,
        "passed": passed,
        "run_id": root.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scenarios": [scenario["name"] for scenario in selected],
        "dataset": {
            "path": dataset.get("_source"),
            "sha256": dataset.get("_sha256"),
            "version": dataset.get("version"),
        },
        "cases": cases,
        "baselines": [case for case in cases if case.get("arm") == "old"],
        "repairs": repairs,
        "rubric": {
            "requested": rubric,
            "status": rubric_status,
            "reason": rubric_reason,
        },
        "outbound_attempts": len(all_outbound),
        "outbound_attempt_details": all_outbound,
        "blocked_read_attempts": len(all_blocked_reads),
        "blocked_read_attempt_details": all_blocked_reads,
        "sandbox": {
            "enforced": True,
            "permission_mode": "ask",
            "safe_tools": sorted(_SAFE_TOOL_NAMES),
            "path_roots": [str(workspace_root), str(root)],
            "read_only_roots": [str(extensions)],
            "plugin_side_effects": "prompt_blocks_and_llm_request_only",
            "blocked_attempts": len(all_outbound),
            "blocked_read_attempts": len(all_blocked_reads),
        },
        "artifacts": _artifact_index(cases),
        "summary": summary,
        "environment": {
            "project_root": resolved_project_root,
            "workspace": str(workspace_root),
            "memory_base": str(memory_base),
            "extensions_home": str(extensions),
            "run_root": str(root),
            "timeout_seconds": timeout,
            "max_turns": max_turns,
            "permission_mode": "ask+allowlist",
            "safe_tools": sorted(_SAFE_TOOL_NAMES),
            "rubric": effective_rubric,
            "judge_backend": judge_backend_name,
            "judge_model": getattr(judge_backend_config, "model", None),
            "model": getattr(
                base_config.llm_backends.get(base_config.default_backend),
                "model",
                None,
            ),
            "language": language,
        },
    }
    _write_json(root / "personal_work_report.json", report)
    (root / "report.md").write_text(_render_markdown(report), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# Presentation and CLI
# ---------------------------------------------------------------------------


def _render_markdown(report: dict[str, Any]) -> str:
    rubric = report.get("rubric") or {}
    lines = [
        "# Personal work evaluation",
        "",
        f"- Status: **{'PASS' if report.get('passed') else 'FAIL'}**",
        f"- Run: `{report.get('run_id')}`",
        f"- Scenarios: {', '.join(report.get('scenarios') or [])}",
        f"- Cases: {report['summary']['passed']}/{report['summary']['total']} passed",
    ]
    for arm_name, counts in sorted((report.get("summary") or {}).get("by_arm", {}).items()):
        lines.append(
            f"- {arm_name} arm: {counts['passed']}/{counts['total']} passed"
        )
    lines.extend([
        f"- Outbound/blocked attempts: {report.get('outbound_attempts', 0)}",
        f"- Informational blocked reads: {report.get('blocked_read_attempts', 0)}",
        f"- Rubric: {rubric.get('status', 'not_requested')}"
        + (f" ({rubric['reason']})" if rubric.get("reason") else ""),
    ])
    if report.get("repairs", {}).get("compared"):
        lines.append(
            f"- Repairs: {report['repairs']['repaired']}/{report['repairs']['total']}"
        )
    lines.extend(["", "## Per-arm cases", "", "| case | arm | result | failures |", "| --- | --- | --- | --- |"])
    for case in report.get("cases") or []:
        failures = "; ".join(case.get("failures") or []) or "none"
        lines.append(
            f"| {case['name']} | {case['arm']} | {'PASS' if case.get('passed') else 'FAIL'} | {failures} |"
        )
    if report.get("baselines"):
        lines.extend(["", "## Old-arm baselines", "", "| case | result | failures |", "| --- | --- | --- |"])
        for case in report["baselines"]:
            failures = "; ".join(case.get("failures") or []) or "none"
            lines.append(
                f"| {case['name']} | {'PASS' if case.get('passed') else 'FAIL'} | {failures} |"
            )
    if report.get("repairs", {}).get("details"):
        lines.extend(["", "## Repairs", "", "| scenario | old new-rule | new new-rule | repaired |", "| --- | --- | --- | --- |"])
        for detail in report["repairs"]["details"]:
            lines.append(
                f"| {detail['scenario']} | {detail['old_new_rule_passed']} | "
                f"{detail['new_new_rule_passed']} | {detail['repaired']} |"
            )
    lines.append("")
    return "\n".join(lines)


def _summary_line(report: dict[str, Any]) -> str:
    return (
        f"{'PASS' if report.get('passed') else 'FAIL'} "
        f"cases={report['summary']['passed']}/{report['summary']['total']} "
        f"baselines={report['summary']['baselines']} "
        f"repairs={report.get('repairs', {}).get('repaired', 0)}/"
        f"{report.get('repairs', {}).get('total', 0)} "
        f"outbound={report.get('outbound_attempts', 0)} "
        f"report={report.get('environment', {}).get('run_root')}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "通过真实 ZeroAgent.run 回放周报配对场景，检查偏好作用域、撤回、等待续跑、"
            "交付物和外部发送次数；不会实际发送任何消息。"
        )
    )
    parser.add_argument("--config", help="ZeroAgent YAML 配置；默认使用项目配置或 ZA_* 环境变量")
    parser.add_argument("--workspace", help="隔离的工作区根目录；每个用例在子目录运行")
    parser.add_argument("--memory-dir", help="隔离的基础记忆目录；候选 SOP 覆盖会复制到每个用例")
    parser.add_argument("--extensions-home", help="隔离的扩展根目录（候选插件放这里）")
    parser.add_argument("--project-root", help="包含运行中 zero_agent 包的根目录（核心候选发布用）")
    parser.add_argument(
        "--scenario",
        dest="scenarios",
        action="append",
        help="只运行指定场景；可重复，也接受逗号分隔；默认全部",
    )
    parser.add_argument("--arm", choices=_ARM_CHOICES, default="both", help="new/old/both；默认 both")
    parser.add_argument("--dataset", help="替换用例 JSON")
    parser.add_argument("--json-out", help="报告 JSON 路径；默认在本次运行目录下")
    parser.add_argument("--run-root", help="本次运行的输出目录")
    parser.add_argument("--rubric", choices=_RUBRIC_CHOICES, default="none", help="可选独立裁判")
    parser.add_argument("--judge-backend", help="与被测模型不同的裁判后端")
    parser.add_argument("--judge-model", help="与被测模型不同的裁判模型 ID")
    parser.add_argument("--timeout", type=float, default=300, help="单个 Agent 阶段超时秒数（默认 300）")
    parser.add_argument("--max-turns", type=int, default=40, help="单个 Agent 阶段最大轮数")
    parser.add_argument("--no-deliver", action="store_true", help="显式声明不投递；评测器始终不会实际发送")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="不启用额外裁判/网络检查；被测 Agent 仍真实运行，不会伪造通过",
    )
    parser.add_argument("--list", action="store_true", help="离线列出用例后退出")
    args = parser.parse_args(argv)

    try:
        dataset = _load_dataset(args.dataset)
        if args.list:
            for scenario in dataset["scenarios"]:
                print(f"{scenario['name']}: {scenario.get('description', '')}")
            return 0
        base_config = (
            AgentConfig.from_yaml(args.config) if args.config else load_default_config()
        )
        if args.config:
            base_config._source_path = None  # type: ignore[attr-defined]
        judge_backend_name = None
        judge_backend_config = None
        if args.rubric == "judge":
            judge_backend_name, judge_backend_config = _resolve_judge_backend(
                base_config,
                backend_name=args.judge_backend,
                model=args.judge_model,
            )
        report = run_scenarios(
            config=base_config,
            scenarios=args.scenarios,
            arm=args.arm,
            workspace=args.workspace,
            memory_dir=args.memory_dir,
            extensions_home=args.extensions_home,
            project_root=args.project_root,
            dataset_path=args.dataset,
            run_root=args.run_root,
            timeout=args.timeout,
            max_turns=args.max_turns,
            rubric="none" if args.offline else args.rubric,
            judge_backend_name=judge_backend_name,
            judge_backend_config=judge_backend_config,
            no_deliver=bool(args.no_deliver),
            offline_requested=bool(args.offline),
        )
        report_path = (
            Path(args.json_out).expanduser().resolve()
            if args.json_out
            else Path(report["environment"]["run_root"]) / "personal_work_report.json"
        )
        if report_path != Path(report["environment"]["run_root"]) / "personal_work_report.json":
            _write_json(report_path, report)
        print(_summary_line(report), flush=True)
        for case in report.get("cases") or []:
            if not case.get("passed"):
                print(f"  FAIL {case['name']}: {'; '.join(case.get('failures') or [])}", flush=True)
        print(f"report: {report_path}", flush=True)
        return 0 if report.get("passed") else 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"personal_work: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
