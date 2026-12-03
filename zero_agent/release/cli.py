"""Command-line entry points for staged self-updates.

Examples::

    python -m zero_agent.release propose --kind sop --name weekly \
        --source /tmp/weekly.md
    python -m zero_agent.release propose --kind plugin --name my_tool \
        --source /tmp/my_tool.py --tests tests/test_extension_runtime.py
    python -m zero_agent.release propose --kind core \
        --target zero_agent/core/hot_restart.py --source /tmp/hot_restart.py \
        --tests tests/test_hot_restart.py
    python -m zero_agent.release verify <id>
    python -m zero_agent.release release <id>
    python -m zero_agent.release rollback <id>

No command accepts a caller-supplied “passed” flag: ``release`` performs
verification itself, including the isolated behavior replay.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

from zero_agent.release.apply import release_candidate, rollback_candidate
from zero_agent.release.store import (
    CandidateError,
    CandidateStore,
    discard_candidate,
    propose_candidate,
)
from zero_agent.release.verify import DEFAULT_TIMEOUT, verify_candidate


def _store(args: argparse.Namespace) -> CandidateStore:
    store = CandidateStore.from_config(
        args.config,
        home=getattr(args, "home", None),
        root=getattr(args, "root", None),
        replay_config=getattr(args, "replay_config", None),
    )
    if getattr(args, "project_root", None):
        store.project_root = Path(args.project_root).expanduser().resolve()
    if getattr(args, "memory_dir", None):
        store.memory_dir = Path(args.memory_dir).expanduser().resolve()
    if getattr(args, "home", None):
        store.extensions_home = Path(args.home).expanduser().resolve()
    if getattr(args, "config", None):
        store.config_path = Path(args.config).expanduser().resolve()
    return store


def _json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _cmd_propose(args: argparse.Namespace) -> int:
    store = _store(args)
    record = propose_candidate(
        store,
        kind=args.kind,
        name=args.name,
        source=Path(args.source),
        target=Path(args.target) if args.target else None,
        tests=args.tests or (),
        notes=args.notes or "",
        base_file=Path(args.base_file) if args.base_file else None,
    )
    if args.json:
        _json(record.to_dict())
    else:
        print(f"staged {record.id} ({record.kind}:{record.name})")
        for target in record.targets:
            print(f"  {target.get('path')}  base={str(target.get('base_sha256'))[:12] or 'missing'}")
        print(f"verify:  python -m zero_agent.release verify {record.id}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = _store(args)
    records = store.records()
    if args.json:
        _json([record.to_dict() for record in records])
        return 0
    for record in records:
        print(f"{record.id}  {record.kind:6}  {record.status:18}  {record.name}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    store = _store(args)
    record = store.get(args.id)
    _json(record.to_dict())
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    store = _store(args)
    result = verify_candidate(store, args.id, timeout=args.timeout)
    if args.json:
        _json({
            "passed": result.passed,
            "errors": result.errors,
            "verification": result.verification,
            "status": result.record.status,
        })
    else:
        print(f"{result.record.id}: {'PASS' if result.passed else 'FAIL'}")
        for error in result.errors:
            print(f"  error: {error}")
        replay = (result.verification or {}).get("replay") or {}
        if replay.get("error"):
            print(f"  replay: {replay['error']}")
        for check in (result.verification or {}).get("checks") or []:
            print(f"  {check.get('name')}: {'ok' if check.get('ok') else 'FAILED'}")
    return 0 if result.passed else 1


def _cmd_release(args: argparse.Namespace) -> int:
    store = _store(args)
    result = release_candidate(store, args.id, timeout=args.timeout)
    record = store.get(args.id)
    if args.json:
        _json({"passed": True, "status": record.status, "release": record.release})
    else:
        print(f"released {record.id} ({record.kind}:{record.name})")
        print(f"backup: {record.release.get('backup_dir')}")
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    store = _store(args)
    record = rollback_candidate(store, args.id)
    if args.json:
        _json({"status": record.status, "rollback": record.rollback})
    else:
        print(f"rolled back {record.id} ({record.kind}:{record.name})")
    return 0


def _cmd_discard(args: argparse.Namespace) -> int:
    store = _store(args)
    record = store.get(args.id)
    discard_candidate(store, record.id)
    if args.json:
        _json({"discarded": record.id})
    else:
        print(f"discarded {record.id}")
    return 0


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=None, help="config.yaml used to resolve homes")
    parser.add_argument("--replay-config", default=None, help="dedicated isolated replay backend config (no live credentials)")
    parser.add_argument("--home", default=None, help="extensions home (defaults to config)")
    parser.add_argument("--root", default=None, help="candidate store root")
    parser.add_argument("--project-root", default=None, help="project root")
    parser.add_argument("--memory-dir", default=None, help="memory dir")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m zero_agent.release",
        description="Stage, verify, release and roll back assistant-proposed self-updates.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    propose = sub.add_parser("propose", aliases=["stage"], help="stage a candidate without touching live files")
    _add_common(propose)
    propose.add_argument("--kind", required=True, choices=("core", "sop", "plugin"))
    propose.add_argument("--name", required=True)
    propose.add_argument("--source", required=True, help="proposed file or plugin directory")
    propose.add_argument("--target", default=None, help="live target (required for core)")
    propose.add_argument("--tests", action="append", default=[], help="relevant test path (core)")
    propose.add_argument("--notes", default="", help="trigger/failure reference")
    propose.add_argument("--base-file", default=None, help="file holding the pre-change base")
    propose.add_argument("--json", action="store_true")
    propose.set_defaults(func=_cmd_propose)

    listing = sub.add_parser("list", help="list candidates")
    _add_common(listing)
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=_cmd_list)

    show = sub.add_parser("show", help="show one candidate manifest")
    _add_common(show)
    show.add_argument("id")
    show.set_defaults(func=_cmd_show)

    verify = sub.add_parser("verify", help="run isolated compile/import/tests/replay")
    _add_common(verify)
    verify.add_argument("id")
    verify.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=_cmd_verify)

    release = sub.add_parser("release", aliases=["promote"], help="re-verify then atomically apply")
    _add_common(release)
    release.add_argument("id")
    release.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    release.add_argument("--json", action="store_true")
    release.set_defaults(func=_cmd_release)

    rollback = sub.add_parser("rollback", help="restore the last-good backup")
    _add_common(rollback)
    rollback.add_argument("id")
    rollback.add_argument("--json", action="store_true")
    rollback.set_defaults(func=_cmd_rollback)

    discard = sub.add_parser("discard", help="delete an unreleased candidate")
    _add_common(discard)
    discard.add_argument("id")
    discard.add_argument("--json", action="store_true")
    discard.set_defaults(func=_cmd_discard)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except CandidateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
