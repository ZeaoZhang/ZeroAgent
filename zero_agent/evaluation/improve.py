"""Offline regression checks and opt-in candidate workflow for zero-agent improve."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import yaml

from zero_agent.core.config import default_config_path, project_root, storage_config
from zero_agent.evaluation.offline import run_offline
from zero_agent.release import CandidateError, CandidateStore, propose_candidate, verify_candidate


class _UsageError(ValueError):
    """Safe to display without including file contents or provider diagnostics."""


def _files(values: list[str], option: str) -> dict[str, Path]:
    result = {}
    for value in values:
        name, _, path = value.partition("=")
        if not name or not path or name in result:
            raise _UsageError(f"{option} requires a unique CASE=FILE")
        result[name] = Path(path).expanduser()
    return result


def _read(path: Path, option: str) -> str:
    if path.is_file() and not path.is_symlink():
        try:
            text = path.read_bytes().decode("utf-8")
            if text.strip() and "\x00" not in text:
                return text
        except (OSError, UnicodeError):
            pass
    raise _UsageError(f"{option} requires a readable, non-empty UTF-8 file (not a symlink)")


def _store(config: str | None, replay_config: str | None = None) -> CandidateStore:
    path = Path(config).expanduser() if config else default_config_path()
    data = None
    has_yaml = path.exists() or bool(config or os.getenv("ZA_CONFIG_PATH"))
    if has_yaml:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise _UsageError("check --config or ZA_CONFIG_PATH: expected readable YAML") from exc
        if not isinstance(data, dict):
            raise _UsageError("check --config: expected a YAML mapping with optional extensions.home")
    try:
        effective = storage_config(data, path)
    except ValueError as exc:
        raise _UsageError("check --config or ZA_CONFIG_PATH and memory_dir") from exc
    return CandidateStore.from_config(path, memory_dir=effective.memory_dir, replay_config=replay_config)


def _propose(report: dict, files: dict[str, Path], config: str | None) -> list[dict]:
    """Only cases evaluated in this invocation can trigger a proposal."""
    cases = {case["name"]: case for case in report["cases"]}
    pending: dict[Path, dict] = {}
    for name, path in files.items():
        if name not in cases:
            raise _UsageError("--propose requires a known case: " + ", ".join(cases))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.md", path.name) or path.stem.endswith(("_", ".")):
            raise _UsageError("--propose requires an SOP file named like weekly.md")
        _read(path, "--propose")
        case = cases[name]
        if not case["passed"]:
            pending.setdefault(path.resolve(), {})[name] = case["failures"]
    if not pending:
        return []
    if len({path.name for path in pending}) != len(pending):
        raise _UsageError("--propose requires distinct target names for different SOP files")
    store = _store(config)
    targets = {}
    seen_targets = set()
    for path in pending:
        try:
            target = store.validate_target("sop", store.root_for_kind("sop") / path.name)
            target_relative = target.relative_to(store.root_for_kind("sop"))
            if target in seen_targets or not target_relative.parts:
                raise CandidateError("duplicate SOP target")
            if target.exists() and not target.is_file():
                raise CandidateError("SOP target must be a regular file")
        except (OSError, RuntimeError, ValueError) as exc:
            raise _UsageError("--propose requires distinct regular SOP targets inside memory/sops") from exc
        targets[path] = target
        seen_targets.add(target)

    proposals = []
    for path, failures in pending.items():
        notes = {"mode": "offline", "dataset_sha256": report["dataset_sha256"], "failures": failures}
        try:
            record = propose_candidate(
                store, kind="sop", name=path.stem, source=path, target=targets[path],
                notes=json.dumps(notes, sort_keys=True),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            staged = ", ".join(item["id"] for item in proposals)
            message = "--propose could not stage the complete batch"
            if staged:
                message += f" (already staged: {staged})"
            raise _UsageError(message) from exc
        proposals.append({"id": record.id, "status": record.status, "cases": list(failures),
                          "candidate_sha256": record.candidate_sha256})
    return proposals


def _replay(args: argparse.Namespace) -> dict:
    backend = args.replay_config or os.getenv("ZA_RELEASE_REPLAY_CONFIG")
    live = Path(args.config).expanduser() if args.config else default_config_path()
    path = Path(backend).expanduser() if backend else None
    if not path or not path.is_file() or (live.exists() and path.samefile(live)):
        raise _UsageError("use --replay-config with a dedicated backend file, not the live config")
    store = _store(args.config, str(path))
    try:
        record = store.get(args.replay)
    except CandidateError as exc:
        raise _UsageError("check --replay ID and --config; use a unique existing candidate ID") from exc
    if record.status in {"released", "rolled_back"}:
        raise _UsageError("--replay requires an unreleased candidate")
    if record.kind == "sop" and not (store.project_root / "zero_agent").is_dir():
        store.project_root = project_root()
    result = verify_candidate(store, record.id)
    replay = result.verification["replay"]
    # Child output, backend errors and the full trace may contain secrets.
    error = ""
    if not result.passed:
        if any(e.startswith(("candidate hash", "staged content", "staged file")) for e in result.errors):
            error = "candidate hash check failed; review staged files"
        elif replay.get("require_sandbox") and not result.verification["isolation"]["applied"]:
            error = "release sandbox unavailable; replay refused"
        else:
            error = "verification failed; inspect the candidate checks and dedicated replay backend"
    return {
        "id": record.id, "passed": result.passed, "status": result.record.status,
        "error": error, "sandbox_applied": result.verification["isolation"]["applied"],
        "report_sha256": replay.get("report_sha256"),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="zero-agent improve", allow_abbrev=False)
    parser.add_argument("--replay", metavar="ID", help="also run real release verification (may use a model)")
    parser.add_argument("--replay-config", help="dedicated replay backend or ZA_RELEASE_REPLAY_CONFIG")
    parser.add_argument("--offline", action="store_true", help="local checks only (default)")
    parser.add_argument("--draft", action="append", default=[], metavar="CASE=FILE",
                        help="grade a local weekly draft in place of a fixture (repeatable)")
    parser.add_argument("--propose", action="append", default=[], metavar="CASE=SOP.md",
                        help="stage this SOP only if CASE fails (repeatable; never promote)")
    parser.add_argument("--config", help="release store config (default: ZA_CONFIG_PATH)")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    args = parser.parse_args(argv)
    try:
        if args.replay is not None and (args.offline or args.propose):
            raise _UsageError("--replay is separate from --offline and --propose")
        if args.replay_config and not args.replay:
            raise _UsageError("--replay-config requires --replay ID")
        files = _files(args.draft, "--draft")
        drafts = {name: _read(path, "--draft") for name, path in files.items()}
        report = run_offline(drafts=drafts)
        report["proposals"] = _propose(report, _files(args.propose, "--propose"), args.config)
        if args.replay is not None:
            report["replay"] = _replay(args)
            report["mode"] = "offline+replay"
            report["passed"] = report["passed"] and report["replay"]["passed"]
    except _UsageError as exc:
        print(f"improve: {exc}", file=sys.stderr)
        return 2
    except ValueError:
        print("improve: check --draft scenario name, release config and candidate manifest", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"improve: check release paths and temporary storage ({type(exc).__name__})", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for case in report["cases"]:
            status = "PASS" if case["passed"] else "FAIL: " + ", ".join(case["failures"])
            print(f"{case['name']}: {status}")
        for staged in report["proposals"]:
            print(f"staged {staged['id']} for {', '.join(staged['cases'])}; review before replay")
        if "replay" in report:
            replay = report["replay"]
            print(f"{replay['id']}: {replay['status']} {replay['error']}".rstrip())
    return 0 if report["passed"] else 1
