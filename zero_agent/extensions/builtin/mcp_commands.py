"""Operator-only MCP commands. Inventory never opens a connection or starts a child."""

from __future__ import annotations

import argparse
import sys
from contextlib import closing
from pathlib import Path

import yaml

from zero_agent.core.config import default_config_path
from zero_agent.extensions.mcp_errors import McpError

from . import mcp_client, mcp_oauth
from .mcp_http import HttpMcpClient


def _home() -> Path:
    # No model, workspace or plugins are needed to manage MCP connections.
    path = default_config_path()
    try:
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.is_file() else {}
        extensions = data.get("extensions") or {}
        return Path(extensions.get("home") or "~/.zeroagent").expanduser()
    except (OSError, ValueError, RuntimeError, AttributeError, TypeError, yaml.YAMLError):
        raise McpError("check extensions.home in config.yaml") from None


def inventory(home: Path) -> list[dict]:
    """Only passive, non-secret metadata; authorized refers to a local OAuth grant."""
    rows = []
    for name, raw in mcp_client.read_servers(home).items():
        authorized = None
        if "oauth" in raw:
            try:
                server = mcp_client.effective_config(raw)
                authorized = mcp_oauth.authorized(home, name, server)
            except (McpError, ValueError, OSError):
                authorized = False
        rows.append({"name": name, "transport": mcp_client.transport(raw),
                     "enabled": mcp_client.enabled(raw), "authorized": authorized})
    return rows


def _check(home: Path, name: str, raw: dict) -> str:
    server = mcp_client.effective_config(raw)
    timeout = mcp_client.validate_config(server)
    if mcp_client.transport(server) == "stdio":
        if not mcp_client.stdio_executable(server):
            raise McpError("stdio executable not found; check command and PATH")
        return "stdio executable available (not started)"
    with closing(HttpMcpClient(home, name, server, timeout)) as client:
        client.start()
        tools = client.list_tools()
        count = len(mcp_client.selected_tools(tools, server))
        return f"connected; {count}/{len(tools)} tools selected"


def _label(name: str) -> str:
    return name if name.isprintable() else mcp_client.sanitize_tool_name(name)


def _run(home: Path, action: str, name: str | None) -> int:
    if action == "list":
        rows = inventory(home)
        if not rows:
            print("No MCP servers configured in mcp.json")
        for row in rows:
            state = "enabled" if row["enabled"] else "disabled"
            if row["authorized"] is not None:
                state += ", authorized" if row["authorized"] else ", login required"
            print(f"{_label(row['name'])}\t{row['transport']}\t{state}")
        return 0

    if action == "logout":
        if name is None:
            raise McpError("specify a server name")
        mcp_oauth.logout(home, name)
        print("Local MCP OAuth grant removed")
        return 0

    servers = mcp_client.read_servers(home)
    if name is not None and name not in servers:
        raise McpError("unknown MCP server; run zero-agent mcp list")
    if action == "check":
        failed = False
        if not servers:
            print("No MCP servers configured in mcp.json")
        for key, raw in servers.items():
            if name is not None and key != name:
                continue
            if not mcp_client.enabled(raw):
                print(f"{_label(key)}: disabled")
                failed |= name is not None
                continue
            try:
                print(f"{_label(key)}: {_check(home, key, raw)}")
            except (McpError, OSError, ValueError, TypeError) as exc:
                reason = str(exc) if isinstance(exc, McpError) else "check server settings in mcp.json"
                print(f"{_label(key)}: {reason}", file=sys.stderr)
                failed = True
        return int(failed)

    if name is None:
        raise McpError("specify a server name")
    raw = servers[name]
    if not mcp_client.enabled(raw) or "oauth" not in raw:
        raise McpError("enable this server and configure oauth in mcp.json before login")
    server = mcp_client.effective_config(raw)
    mcp_oauth.login(home, name, server)
    print("MCP authorization saved")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="zero-agent mcp")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="list configured servers and local OAuth status offline")
    check = commands.add_parser("check", help="probe HTTP or locate stdio commands without executing them")
    check.add_argument("name", nargs="?")
    for action, help_text in (("login", "authorize in the browser"), ("logout", "remove local authorization")):
        commands.add_parser(action, help=help_text).add_argument("name")
    args = parser.parse_args(argv)
    try:
        return _run(_home(), args.action, getattr(args, "name", None))
    except McpError as exc:
        print(f"MCP: {exc}", file=sys.stderr)
    except (OSError, ValueError, TypeError, RecursionError):
        print("MCP operation failed; check mcp.json, OAuth settings and permissions", file=sys.stderr)
    return 1
