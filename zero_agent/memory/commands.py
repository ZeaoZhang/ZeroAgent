"""Offline history, guarded undo and deterministic memory cleanup."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

import yaml

from zero_agent.core.config import load_default_config
from zero_agent.core.exceptions import ConfigError
from zero_agent.memory.manager import MemoryManager


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="zero-agent memory")
    commands = parser.add_subparsers(dest="command", required=True)
    history = commands.add_parser("history", help="recent changes, newest first")
    history.add_argument("--limit", type=int, default=50, help="number of changes (1–1000)")
    undo = commands.add_parser("undo", help="restore one change unless superseded")
    undo.add_argument("id", help="change ID from history")
    organize = commands.add_parser("organize", help="collapse duplicate adjacent memory bullets")
    mode = organize.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview only (default)")
    mode.add_argument("--apply", action="store_true", help="write reversible changes")
    for command in (history, undo, organize):
        command.add_argument("--json", action="store_true", help="JSON output; history includes text")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        config = load_default_config(require_explicit=True)
        manager = MemoryManager(config.memory_dir, config.workspace_dir)
    except (ConfigError, OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        print("memory: cannot load configuration; check ZA_CONFIG_PATH and memory_dir", file=sys.stderr)
        return 2

    try:
        if args.command == "history":
            result = manager.history(args.limit)
            if not args.json:
                if not result:
                    print("No recorded changes.")
                for row in result:
                    status = "undoable" if row["undoable"] else "superseded"
                    print(row["id"], row["path"], row["source"], row["task_id"], status)
        elif args.command == "undo":
            manager.undo(args.id)
            result = {"ok": True, "id": args.id}
            if not args.json:
                print(f"Undid {args.id}.")
        else:
            result = manager.organize(dry_run=not args.apply)
            if not args.json:
                print("Applied:" if args.apply else "Preview (use --apply to write):")
                for change in result["changes"]:
                    print(f"{change['path']}: {change['removed']} {change['reason']}")
                if not result["changes"]:
                    print("No changes.")
                for path in result["skipped"]:
                    print(f"Skipped {path}: sensitive or unreadable.")
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, sqlite3.Error, UnicodeError):
        print("memory: cannot access storage; check permissions and UTF-8 files", file=sys.stderr)
    except ValueError as exc:
        print(f"memory: {exc}", file=sys.stderr)
    return 1
