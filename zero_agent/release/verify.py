"""隔离验证：在真实候选源码副本上做编译/导入/相关测试与行为回放.

验证记录绑定三层哈希：候选暂存内容、改动前 live 基础状态、行为回放报告。
``release`` 每次都会重新执行本模块，而不是信任调用方传入的“已通过”标志；
因此生产发布无法通过伪造 JSON 或跳过回放来绕过。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from zero_agent.release.sandbox import run_sandboxed
from zero_agent.release.store import (
    CandidateError,
    CandidateRecord,
    CandidateStore,
    _atomic_write,
    _ignore_bytecode,
    _safe_relative,
    _write_json,
    base_fingerprint,
    file_sha256,
    refresh_candidate_hash,
)

SCHEMA_VERSION = 1
PERSONAL_WORK_MODULE = "zero_agent.evaluation.personal_work"
DEFAULT_TIMEOUT = 300

#: 核心模块 → 默认相关测试。显式 ``--tests`` 优先于该映射；映射不到时
#: 核心候选必须自带测试，否则验证失败（不能拿“没有测试”当通过）。
_CORE_TEST_MAP = {
    "hot_restart.py": ("tests/test_hot_restart.py",),
    "self_prompt.py": ("tests/test_self_prompt.py",),
    "agent.py": ("tests/test_agent.py",),
    "completion.py": ("tests/test_completion.py",),
    "checkpoint.py": ("tests/test_hot_restart.py",),
    "handler.py": ("tests/test_handler.py",),
    "types.py": ("tests/test_agent.py",),
    "loop.py": ("tests/test_loop.py",),
    "runtime.py": ("tests/test_extension_runtime.py", "tests/test_extension_fixes.py"),
    "context.py": ("tests/test_extension_runtime.py",),
}


def default_tests_for_core(targets: list[dict[str, Any]]) -> list[str]:
    """Return the relevant test files for the changed core modules."""

    found: list[str] = []
    for target in targets:
        for name in Path(str(target.get("path", ""))).name.split():
            tests = _CORE_TEST_MAP.get(name)
            if tests:
                found.extend(tests)
    return list(dict.fromkeys(found))


def _tail(text: str, limit: int = 4000) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[-limit:]


def _check(
    name: str,
    command: list[str],
    *,
    returncode: Optional[int] = None,
    stdout: str = "",
    stderr: str = "",
    ok: bool = False,
    error: str = "",
    sandbox: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "command": list(command),
        "returncode": returncode,
        "ok": bool(ok),
        "stdout_tail": _tail(stdout),
        "stderr_tail": _tail(stderr),
        "error": str(error or ""),
        "sandbox": dict(sandbox or {}),
    }


def _run_sandboxed(
    command: list[str],
    *,
    cwd: Path,
    isolation_root: Path,
    env: dict[str, str],
    timeout: int,
) -> tuple[int, str, str, dict[str, Any]]:
    result = run_sandboxed(
        command,
        cwd=cwd,
        isolation_root=isolation_root,
        env=env,
        timeout=timeout,
        writable_roots=[isolation_root],
    )
    sandbox = {
        "applied": bool(result.get("applied")),
        "kind": result.get("kind", ""),
        "reason": result.get("reason", ""),
        "profile_sha256": result.get("profile_sha256", ""),
    }
    return int(result.get("returncode", 126)), result.get("stdout", ""), result.get("stderr", ""), sandbox


_SECRET_ENV_MARKERS = (
    "API_KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "AUTH",
)


def _isolated_env(run_dir: Path, *, pythonpath: Path, scrub_secrets: bool = False) -> dict[str, str]:
    """Build an env with temp HOME/TMPDIR and no live resume/config pointers.

    This is *not* the isolation boundary; :mod:`zero_agent.release.sandbox`
    must also apply, or verification stops. ``scrub_secrets`` removes live
    credential-like env vars so a dedicated replay config must carry its own
    scoped backend (or use ``ZA_RELEASE_REPLAY_*`` variables).
    """

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {
            "ZA_RESUME_CHECKPOINT",
            "ZA_HOT_RESTART",
            "ZA_CONFIG_PATH",
            "ZA_RELEASE_HOME",
            "ZA_RELEASE_ROOT",
        }
    }
    if scrub_secrets:
        env = {
            key: value
            for key, value in env.items()
            if key.startswith("ZA_RELEASE_REPLAY_")
            or not any(marker in key.upper() for marker in _SECRET_ENV_MARKERS)
        }
    home = run_dir / "home"
    tmp = run_dir / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    env.update({
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "ZA_CANDIDATE_ISOLATION": "1",
        "PYTHONPATH": str(pythonpath),
    })
    return env


def _copy_tree(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return
    shutil.copytree(src, dst, ignore=_ignore_bytecode, dirs_exist_ok=True)


def _overlay_candidate_files(record: CandidateRecord, destination_root: Path) -> None:
    """Copy staged bytes to a prepared tree, refusing unsafe paths."""

    for target in record.targets:
        relative = _safe_relative(str(target.get("stage", "")))
        source = record.directory / "stage" / relative
        if not source.is_file():
            raise CandidateError(f"staged file missing: {source}")
        destination = destination_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _prepare_core_repo(
    record: CandidateRecord,
    store: CandidateStore,
    run_dir: Path,
) -> Path:
    """Copy the live package and tests, then overlay genuine candidate bytes."""

    repo = run_dir / "repo"
    live_package = store.project_root / "zero_agent"
    if not live_package.is_dir():
        raise CandidateError(f"live core package not found: {live_package}")
    shutil.copytree(live_package, repo / "zero_agent", ignore=_ignore_bytecode)
    for target in record.targets:
        relative = Path(str(target.get("relative", "")))
        if not relative.parts or relative.parts[0] != "zero_agent":
            raise CandidateError("core candidate target must be under zero_agent/")
        stage = record.directory / "stage" / _safe_relative(str(target.get("stage", "")))
        if not stage.is_file():
            raise CandidateError(f"staged file missing: {stage}")
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stage, destination)

    tests = list(record.tests or default_tests_for_core(record.targets))
    if not tests:
        raise CandidateError(
            "core candidate has no relevant tests; pass --tests with at least one test file"
        )
    for relative in tests:
        test_path = _safe_relative(relative)
        if test_path.parts[0] != "tests":
            raise CandidateError(f"core tests must live under tests/: {relative}")
        source = store.project_root / test_path
        if not source.is_file():
            raise CandidateError(f"test file not found: {source}")
        destination = repo / test_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    for support in ("tests/__init__.py", "tests/conftest.py"):
        source = store.project_root / support
        if source.is_file():
            destination = repo / support
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    pyproject = store.project_root / "pyproject.toml"
    if pyproject.is_file():
        shutil.copy2(pyproject, repo / "pyproject.toml")
    return repo


def _compile_files(root: Path, record: CandidateRecord) -> dict[str, Any]:
    """Compile every staged Python target with the stdlib compiler."""

    command = [sys.executable, "-c", "import pathlib,sys; [compile(p.read_text(encoding='utf-8'), str(p), 'exec') for p in pathlib.Path(sys.argv[1]).rglob('*.py') if '__pycache__' not in p.parts]", str(root)]
    try:
        for target in record.targets:
            path = Path(str(target["path"]))
            stage = record.directory / "stage" / _safe_relative(str(target.get("stage", "")))
            if path.suffix == ".py":
                compile(stage.read_text(encoding="utf-8"), str(path), "exec")
    except SyntaxError as exc:
        return _check(
            "compile",
            command,
            returncode=1,
            stderr=f"{exc.filename}:{exc.lineno}: {exc.msg}",
            error=str(exc),
        )
    except (OSError, UnicodeDecodeError) as exc:
        return _check("compile", command, returncode=1, stderr=str(exc), error=str(exc))
    return _check("compile", command, returncode=0, ok=True)


def _compile_tree(root: Path) -> dict[str, Any]:
    """Compile every Python module in the isolated candidate tree."""

    command = [sys.executable, "-c", "compile all candidate modules", str(root)]
    try:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
    except SyntaxError as exc:
        return _check(
            "compile",
            command,
            returncode=1,
            stderr=f"{exc.filename}:{exc.lineno}: {exc.msg}",
            error=str(exc),
        )
    except (OSError, UnicodeDecodeError) as exc:
        return _check("compile", command, returncode=1, stderr=str(exc), error=str(exc))
    return _check("compile", command, returncode=0, ok=True)


def _run_core_checks(
    record: CandidateRecord,
    store: CandidateStore,
    run_dir: Path,
    *,
    timeout: int,
) -> tuple[list[dict[str, Any]], Optional[Path]]:
    repo = _prepare_core_repo(record, store, run_dir)
    checks: list[dict[str, Any]] = [_compile_tree(repo / "zero_agent")]
    if not checks[-1]["ok"]:
        return checks, repo

    env = _isolated_env(run_dir, pythonpath=repo, scrub_secrets=True)
    smoke = [sys.executable, "-c", (
        "import zero_agent, zero_agent.core.agent, zero_agent.core.loop, "
        "zero_agent.extensions.runtime, zero_agent.extensions.context, "
        "zero_agent.runners.cli"
    )]
    code, out, err, sandbox = _run_sandboxed(
        smoke, cwd=repo, isolation_root=run_dir, env=env, timeout=min(timeout, 60),
    )
    checks.append(_check(
        "import", smoke, returncode=code, stdout=out, stderr=err,
        ok=code == 0 and sandbox.get("applied") is True,
        error="" if sandbox.get("applied") else sandbox.get("reason", "sandbox unavailable"),
        sandbox=sandbox,
    ))
    if code != 0 or not sandbox.get("applied"):
        return checks, repo

    tests = list(record.tests or default_tests_for_core(record.targets))
    test_cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests]
    code, out, err, sandbox = _run_sandboxed(
        test_cmd, cwd=repo, isolation_root=run_dir, env=env, timeout=timeout,
    )
    checks.append(_check(
        "tests", test_cmd, returncode=code, stdout=out, stderr=err,
        ok=code == 0 and sandbox.get("applied") is True,
        error="" if sandbox.get("applied") else sandbox.get("reason", "sandbox unavailable"),
        sandbox=sandbox,
    ))
    return checks, repo


def _prepare_replay_env(
    record: CandidateRecord,
    store: CandidateStore,
    run_dir: Path,
    *,
    core_repo: Optional[Path],
    require_config: bool,
) -> dict[str, Any]:
    """Create isolated config/memory/extensions/workspace for a replay run."""

    replay = run_dir / "replay"
    replay.mkdir(parents=True, exist_ok=True)
    memory = replay / "memory"
    extensions_home = replay / "extensions_home"
    workspace = replay / "workspace"
    for directory in (memory, extensions_home, workspace):
        directory.mkdir(parents=True, exist_ok=True)

    if core_repo is not None:
        base_project = core_repo
    else:
        # Plugin/SOP replay still runs the live core, but from a temp copy so
        # the OS sandbox never needs read access to the user's project/home.
        base_project = replay / "repo"
        shutil.copytree(
            store.project_root / "zero_agent",
            base_project / "zero_agent",
            ignore=_ignore_bytecode,
            dirs_exist_ok=True,
        )

    # Candidate sandbox gets synthetic inputs only: no live extensions, skills,
    # mcp.json, bot/channel config, memory, sessions, or credentials.
    (extensions_home / "extensions").mkdir(parents=True, exist_ok=True)
    (extensions_home / "skills").mkdir(parents=True, exist_ok=True)
    if record.kind == "plugin":
        _overlay_candidate_files(record, extensions_home / "extensions")
    elif record.kind == "sop":
        for target in record.targets:
            stage = record.directory / "stage" / _safe_relative(str(target.get("stage", "")))
            destination = memory / "sops" / Path(str(target["path"])).name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage, destination)
    # core candidates are already overlaid in ``core_repo``; no live memory.

    config = replay / "config.yaml"
    replay_config = store.replay_config
    if replay_config is None:
        if require_config:
            raise CandidateError(
                "no isolated replay backend configured; pass --replay-config "
                "(or ZA_RELEASE_REPLAY_CONFIG) with a dedicated, credential-scoped "
                "backend instead of the live config"
            )
        config_data: dict[str, Any] = {"llm_backends": {}, "default_backend": ""}
    else:
        if not replay_config.is_file():
            raise CandidateError(f"replay config not found: {replay_config}")
        import yaml

        loaded = yaml.safe_load(replay_config.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise CandidateError("replay config must be a YAML object")
        # Whitelist model-backend fields only; never import channels/bots/MCP
        # or other live account configuration into candidate-readable storage.
        allowed = {
            "llm_backends",
            "default_backend",
            "max_turns",
            "language",
            "failover_backends",
            "litellm_model_cost_map",
        }
        config_data = {key: loaded[key] for key in allowed if key in loaded}
    config_data["workspace_dir"] = str(workspace)
    config_data["memory_dir"] = str(memory)
    config_data["sessions_dir"] = str(replay / "sessions")
    config_data["log_dir"] = str(replay / "logs")
    config_data["extensions"] = {
        "home": str(extensions_home),
        "enabled": True,
    }
    # The release gate is independent of ask/full; replay runs with the
    # explicit full mode so no tool-approval gate can hide a regression.
    config_data["permissions"] = {"mode": "full"}
    _atomic_write(
        config,
        (json.dumps(config_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )

    return {
        "root": replay,
        "config": config,
        "memory_dir": memory,
        "extensions_home": extensions_home,
        "workspace": workspace,
        "project_root": base_project,
        "pythonpath": base_project,
        "replay_config": str(replay_config) if replay_config else "",
    }


def _personal_work_command(replay: dict[str, Any], report_path: Path, *, timeout: int) -> list[str]:
    """Real-mode personal-work invocation (never ``--offline``)."""

    return [
        sys.executable,
        "-m",
        PERSONAL_WORK_MODULE,
        "--config", str(replay["config"]),
        "--workspace", str(replay["workspace"]),
        "--memory-dir", str(replay["memory_dir"]),
        "--extensions-home", str(replay["extensions_home"]),
        "--project-root", str(replay["project_root"]),
        "--scenario", "all",
        "--arm", "both",
        "--json-out", str(report_path),
        "--timeout", str(max(30, int(timeout))),
        "--no-deliver",
    ]


def _default_replay_runner(replay: dict[str, Any], report_path: Path, *, timeout: int) -> dict[str, Any]:
    command = _personal_work_command(replay, report_path, timeout=timeout)
    run_root = Path(replay["root"]).parent
    env = _isolated_env(run_root, pythonpath=Path(replay["pythonpath"]), scrub_secrets=True)
    code, out, err, sandbox = _run_sandboxed(
        command,
        cwd=Path(replay["project_root"]),
        isolation_root=run_root,
        env=env,
        timeout=timeout,
    )
    report: dict[str, Any] = {}
    if report_path.is_file():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            report = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            report = {}
    return {
        "command": command,
        "returncode": code,
        "stdout_tail": _tail(out),
        "stderr_tail": _tail(err),
        "report": report,
        "report_path": str(report_path),
        "report_sha256": file_sha256(report_path),
        "sandbox": sandbox,
    }


ReplayRunner = Callable[[dict[str, Any], Path], dict[str, Any]]


def _evaluate_replay(
    replay_result: dict[str, Any],
    *,
    require_sandbox: bool,
) -> tuple[bool, str]:
    """Reject fabricated/partial/offline/outbound passes using WorkReplay's schema."""

    if require_sandbox:
        sandbox = replay_result.get("sandbox") or {}
        if not sandbox.get("applied"):
            return False, (
                "real OS sandbox could not be applied; refusing validation: "
                + str(sandbox.get("reason") or "unknown")
            )
    code = replay_result.get("returncode")
    if code != 0:
        return False, f"behavior replay exited with {code}"
    report = replay_result.get("report")
    if not isinstance(report, dict) or not report:
        return False, "behavior replay produced no JSON report"
    if report.get("report_version") != 1:
        return False, "behavior replay report_version is not 1"
    if report.get("mode") != "real":
        return False, f"behavior replay mode is {report.get('mode')!r}, expected 'real'"
    if report.get("skipped") or report.get("replay_skipped"):
        return False, "behavior replay was skipped"
    if report.get("passed") is not True:
        return False, "behavior replay did not pass"
    report_sandbox = report.get("sandbox")
    if not isinstance(report_sandbox, dict) or report_sandbox.get("enforced") is not True:
        return False, "behavior replay report does not confirm evaluator sandbox enforcement"
    if str(report_sandbox.get("permission_mode") or "") != "ask":
        return False, "behavior replay evaluator sandbox is not in ask mode"
    if int(report_sandbox.get("blocked_attempts") or 0) != 0:
        return False, "behavior replay recorded blocked/outbound attempts"
    if "outbound_attempts" not in report:
        return False, "behavior replay report omits outbound_attempts"
    if int(report.get("outbound_attempts") or 0) != 0:
        return False, "behavior replay attempted outbound delivery"
    cases = report.get("cases")
    if not isinstance(cases, list) or not cases:
        return False, "behavior replay reported no executed cases"
    for case in cases:
        if not isinstance(case, dict):
            return False, "behavior replay case entry is malformed"
        if case.get("skipped") is not False:
            return False, "behavior replay contains skipped cases"
        if case.get("passed") is not True:
            return False, "behavior replay contains failed cases"
        failures = case.get("failures")
        if isinstance(failures, list) and failures:
            return False, "behavior replay case has failures"
    arms = {case.get("arm") for case in cases if case.get("arm")}
    if arms and not {"new", "old"}.issubset(arms):
        return False, "behavior replay did not execute both new and old arms"
    summary = report.get("summary")
    if isinstance(summary, dict):
        if int(summary.get("failed") or 0) != 0:
            return False, "behavior replay summary reports failures"
        if summary.get("total") is not None and int(summary["total"]) <= 0:
            return False, "behavior replay summary reports no scenarios"
    if not replay_result.get("report_sha256"):
        return False, "behavior replay report is not hash-bound"
    return True, ""


def _run_replay(
    record: CandidateRecord,
    store: CandidateStore,
    run_dir: Path,
    *,
    core_repo: Optional[Path],
    timeout: int,
    replay_runner: Optional[ReplayRunner],
) -> dict[str, Any]:
    require_sandbox = replay_runner is None
    replay = _prepare_replay_env(
        record, store, run_dir,
        core_repo=core_repo,
        require_config=replay_runner is None,
    )
    report_path = Path(replay["root"]) / "personal_work_report.json"
    if replay_runner is not None:
        result = replay_runner(replay, report_path)
    else:
        result = _default_replay_runner(replay, report_path, timeout=timeout)
    result = dict(result or {})
    if "report_sha256" not in result:
        result["report_sha256"] = file_sha256(report_path)
    ok, error = _evaluate_replay(result, require_sandbox=require_sandbox)
    result["passed"] = ok
    result["error"] = error
    result["require_sandbox"] = require_sandbox
    result["environment_root"] = str(replay["root"])
    result["paths"] = {
        "config": str(replay["config"]),
        "memory_dir": str(replay["memory_dir"]),
        "extensions_home": str(replay["extensions_home"]),
        "workspace": str(replay["workspace"]),
        "project_root": str(replay["project_root"]),
    }
    return result


@dataclass
class VerificationResult:
    record: CandidateRecord
    passed: bool
    verification: dict[str, Any]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return self.passed


def verify_candidate(
    store: CandidateStore,
    record_id: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
) -> VerificationResult:
    """Public verification: real OS-sandboxed replay only."""

    return _verify_candidate(store, record_id, timeout=timeout)


def _verify_candidate(
    store: CandidateStore,
    record_id: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    replay_runner: Optional[ReplayRunner] = None,
    test_runner: Any = None,
) -> VerificationResult:
    """Verification core; injections exist only for pytest substitution."""

    record = store.get(record_id)
    if record.status == "rolled_back":
        raise CandidateError("rolled-back candidates cannot be re-verified")
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    errors: list[str] = []
    checks: list[dict[str, Any]] = []
    run_dir = record.directory / "runs" / f"verify-{uuid.uuid4().hex}"
    run_dir.mkdir(parents=True, exist_ok=False)

    try:
        fresh_hash = refresh_candidate_hash(record)
        if fresh_hash != record.candidate_sha256:
            raise CandidateError("candidate hash mismatch before verification")

        core_repo: Optional[Path] = None
        if record.kind == "core":
            if test_runner is not None:
                core_repo = _prepare_core_repo(record, store, run_dir)
                checks = list(test_runner(record, store, run_dir, core_repo))
            else:
                checks, core_repo = _run_core_checks(record, store, run_dir, timeout=timeout)
            if any(not check.get("ok") for check in checks):
                errors.append("core compile/import/tests failed")
        else:
            compile_check = _compile_files(record.directory / "stage", record)
            checks.append(compile_check)
            if not compile_check["ok"]:
                errors.append("candidate source does not compile")

        replay_result = _run_replay(
            record,
            store,
            run_dir,
            core_repo=core_repo,
            timeout=timeout,
            replay_runner=replay_runner,
        )
        if not replay_result.get("passed"):
            errors.append(str(replay_result.get("error") or "behavior replay failed"))
    except CandidateError as exc:
        errors.append(str(exc))
        replay_result = {"passed": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - verification failure must not crash the caller
        errors.append(f"verification crashed: {exc}")
        replay_result = {"passed": False, "error": str(exc)}

    verification = {
        "schema": SCHEMA_VERSION,
        "candidate_id": record.id,
        "candidate_sha256": record.candidate_sha256,
        "base_fingerprint": base_fingerprint(record),
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "checks": checks,
        "replay": replay_result,
        "isolation": {
            "mode": "os-sandbox",
            "required": bool(replay_result.get("require_sandbox")),
            "applied": bool((replay_result.get("sandbox") or {}).get("applied")),
        },
        "errors": errors,
        "passed": not errors and bool(checks) and bool(replay_result.get("passed")),
    }
    verification_path = record.directory / "verification.json"
    _write_json(verification_path, verification)
    record.verification = verification
    record.status = "verified" if verification["passed"] else "verification_failed"
    store.save(record)
    return VerificationResult(
        record=record,
        passed=bool(verification["passed"]),
        verification=verification,
        errors=errors,
    )


def assert_current_verification(record: CandidateRecord) -> None:
    """Reject a missing/stale verification record before applying changes."""

    verification = record.verification or {}
    if not verification.get("passed"):
        raise CandidateError("candidate has no passing verification")
    if verification.get("candidate_sha256") != record.candidate_sha256:
        raise CandidateError("verification is bound to different candidate content")
    if verification.get("base_fingerprint") != base_fingerprint(record):
        raise CandidateError("verification is bound to a different base state")
    replay = verification.get("replay") or {}
    if not replay.get("passed") or not replay.get("report_sha256"):
        raise CandidateError("verification has no passing, hash-bound behavior replay")
    if replay.get("returncode") != 0:
        raise CandidateError("behavior replay did not complete")
    if replay.get("require_sandbox") and not (replay.get("sandbox") or {}).get("applied"):
        raise CandidateError("verification replay did not run in a real OS sandbox")
    checks = verification.get("checks") or []
    if not checks or any(not check.get("ok") for check in checks):
        raise CandidateError("verification checks are incomplete or failed")
