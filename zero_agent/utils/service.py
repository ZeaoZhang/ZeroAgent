"""Local Web2 ownership. Only the bridge holding the lock can stop itself."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import deque
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import quote

import yaml

from zero_agent.core.config import default_config_path, load_default_config
from zero_agent.core.exceptions import ConfigError
from zero_agent.utils.upgrade import pinned_module_argv

_HOST = '127.0.0.1'


class ServiceError(Exception):
    """A safe, user-facing service error."""


def _home(starting: bool) -> Path:
    if starting:
        home = load_default_config().extensions_home
    else:
        # Stopping a service must still work after provider credentials expire
        # or the terminal that supplied an environment variable is gone.
        path = default_config_path()
        data = (yaml.safe_load(path.read_text(encoding='utf-8')) or {}) if path.is_file() else {}
        home = (data.get('extensions') or {}).get('home')
    return Path(home or '~/.zeroagent').expanduser().absolute()


def _directory(home: Path) -> Path:
    root = home / 'service'
    for path, mask in ((home, 0o022), (root, 0o077)):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or (os.name == 'posix' and (
                info.st_uid != os.getuid() or info.st_mode & mask))):
            raise ServiceError('Use a private, owned extensions home and service directory (0700).')
    return root


@contextmanager
def _lock(root: Path):
    # Never unlink or replace the lock inode: it must survive stale PID cleanup.
    lock = root / 'lock'
    if lock.is_symlink() or (lock.exists() and (not lock.is_file() or lock.stat().st_nlink != 1)):
        raise ServiceError('Unsafe service lock; use a private regular file.')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
        else:
            yield True
    finally:
        os.close(fd)


@contextmanager
def offline(home: Path):
    """Exclude managed bridge starts while restoring the configured data."""
    root = _directory(home)
    with _lock(root) as acquired:
        if not acquired:
            raise ServiceError('Web2 busy; stop it with zero-agent stop before retrying.')
        (root / 'owner.json').unlink(missing_ok=True)
        yield root


def _owner(root: Path) -> dict | None:
    with _lock(root) as acquired:
        if acquired:
            return None  # including a stale PID, even if the OS has reused it
    path = root / 'owner.json'
    if path.is_symlink() or not path.is_file():
        raise ServiceError('Service starting, stopping or offline for maintenance; retry shortly.')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not (type(data['pid']) is int and data['pid'] > 0 and type(data['port']) is int
            and 0 < data['port'] < 65536 and re.fullmatch('[0-9a-f]{32}', data['instance'])):
        raise ServiceError('Invalid service ownership record; no action taken.')
    return data


def _request(root: Path, owner: dict, action: str) -> Path:
    return root / f"{owner['pid']}-{owner['instance']}.{action}"


def _notify(root: Path, owner: dict, action: str) -> None:
    # An unrelated process, even one with exactly the recorded PID, cannot be
    # signalled. A fresh service instance never honours its predecessor's mail.
    request = _request(root, owner, action)
    request.touch(mode=0o600, exist_ok=False)
    try:
        until = time.monotonic() + 10
        while time.monotonic() < until:
            time.sleep(0.1)
            if action == 'open':
                try:
                    failed = request.stat().st_size
                except FileNotFoundError:
                    return
                if failed:
                    raise ServiceError('Browser unavailable. Run zero-agent service open on a desktop.')
            else:
                with _lock(root) as acquired:
                    if acquired:
                        return
        raise ServiceError('No acknowledgement; check zero-agent status and logs.')
    finally:
        request.unlink(missing_ok=True)


def _status(owner: dict) -> None:
    print(f"Web2 running (PID {owner['pid']}) on {_HOST}:{owner['port']}", flush=True)


def _log_path(root: Path) -> Path:
    path = root / 'service.log'
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ServiceError('Unsafe service log; use a private regular file.')
    return path


def _event(root: Path, message: str) -> None:
    # Lifecycle events only, never subprocess output or exception details.
    path = _log_path(root)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags, 0o600), 'a', encoding='utf-8') as f:
        print(time.strftime('%Y-%m-%d %H:%M:%S'), message, file=f)


def _logs(root: Path, count: int) -> None:
    if not 1 <= count <= 10000:
        raise ServiceError('Use --lines 1..10000.')
    path = _log_path(root)
    if not path.exists():
        print('No service events yet.')
        return
    with path.open(encoding='utf-8') as f:
        sys.stdout.writelines(deque(f, count))


def _detach(root: Path, port: int) -> dict:
    child = subprocess.Popen(
        # Preserve the launch directory for relative config paths, while using
        # the same installed package (or development checkout) as this CLI.
        pinned_module_argv('zero_agent.utils.service', 'start', '--foreground', '--port', str(port)),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=os.name == 'posix',
        creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                       if os.name == 'nt' else 0),
    )
    # Do not probe a possibly unrelated listener, much less send it a token.
    until = time.monotonic() + 30
    while child.poll() is None and time.monotonic() < until:
        time.sleep(0.1)
        if (root / 'owner.json').is_file():
            owner = _owner(root)
            if owner and owner['pid'] == child.pid:
                return owner
    raise ServiceError('Startup not confirmed; check zero-agent logs, status or start --foreground.')


def _browse(port: int, token: str) -> bool:
    # Only this bound process has the token; Web2 consumes and clears the
    # fragment. It never reaches the HTTP request, status, logs or PID file.
    try:
        return webbrowser.open(f'http://{_HOST}:{port}/#token={quote(token, safe="")}')
    except (webbrowser.Error, OSError):
        return False


async def _serve(root: Path, port: int, launch: bool) -> None:
    from zero_agent.frontends import desktop_bridge as bridge

    with ExitStack() as stack:
        try:
            listeners = stack.enter_context(bridge.reserve_bridge_listeners(_HOST, port))
        except bridge.BridgeBindError:
            raise ServiceError('Cannot bind Web2; choose a free loopback port with --port.') from None
        security = bridge.load_bridge_security(_HOST, port)
        bridge.adopt_bridge_token(security)
        owner = dict(pid=os.getpid(), instance=secrets.token_hex(16), port=port)
        path = root / 'owner.json'
        stop = _request(root, owner, 'stop')
        browser = _request(root, owner, 'open')
        done = asyncio.Event()
        if os.name == 'posix' and threading.current_thread() is threading.main_thread():
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, done.set)
        runner = await bridge.start_bound_bridge(listeners, security)
        try:
            _event(root, f'Web2 running PID {owner["pid"]} on {_HOST}:{port}')
            with tempfile.NamedTemporaryFile('w', dir=root, delete=False) as f:
                json.dump(owner, f)
            os.replace(f.name, path)
            _status(owner)
            if launch and not await asyncio.to_thread(_browse, port, security.token):
                print('Browser unavailable; retry with zero-agent service open.', file=sys.stderr)
            while not done.is_set() and not stop.exists():
                if browser.is_file() and not browser.is_symlink():
                    try:
                        if not browser.stat().st_size:
                            if await asyncio.to_thread(_browse, port, security.token):
                                browser.unlink(missing_ok=True)
                            else:
                                with browser.open('r+b') as response:
                                    response.write(b'failed')
                    except FileNotFoundError:
                        pass  # the requesting CLI timed out
                await asyncio.sleep(0.2)
        finally:
            path.unlink(missing_ok=True)
            await runner.cleanup()
            _event(root, f'Web2 stopped PID {owner["pid"]}')


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog='zero-agent service', description='Manage one loopback-only Web2 per extensions home.',
        epilog='Use zero-agent start --open to start or reopen without printing a bridge token.',
    )
    subs = parser.add_subparsers(dest='command', required=True)
    for command in ('start', 'restart'):
        start = subs.add_parser(command, help=f'{command.capitalize()} Web2 (detached by default)')
        start.add_argument('--port', type=int, help='Loopback port (current port, BRIDGE_PORT or 14168)')
        mode = start.add_mutually_exclusive_group()
        mode.add_argument('--foreground', action='store_true', help='Stay attached; Ctrl-C to stop')
        mode.add_argument('--detach', action='store_true', help='Run in the background (default)')
        start.add_argument('--open', action='store_true', help='Open Web2 securely after binding')
    subs.add_parser('open', help='Reopen the running Web2 in a local browser')
    logs = subs.add_parser('logs', help='Show private lifecycle events, not messages or HTTP requests')
    logs.add_argument('-n', '--lines', type=int, default=50, help='Last N lines (default 50)')
    subs.add_parser('status', help='Show the managed Web2 status')
    subs.add_parser('stop', help='Ask only the managed Web2 instance to shut down')
    args = parser.parse_args(argv)
    try:
        home = _home(args.command in ('start', 'restart'))
        root = _directory(home)
        if args.command == 'logs':
            _logs(root, args.lines)
            return 0
        owner = _owner(root)
        if args.command in ('status', 'open', 'stop'):
            if args.command == 'stop' and owner:
                _notify(root, owner, 'stop')
                owner = None
            if args.command == 'open':
                if not owner:
                    raise ServiceError('Web2 stopped; use zero-agent start --open.')
                _notify(root, owner, 'open')
            if owner:
                _status(owner)
            else:
                print('Web2 stopped')
            return 0
        port = args.port
        if port is None:
            port = owner['port'] if owner else int(os.getenv('BRIDGE_PORT', '14168'))
        if not 0 < port < 65536:
            raise ServiceError('Use --port 1..65535.')
        if owner and args.command == 'restart':
            _notify(root, owner, 'stop')
            owner = None
        if owner and (args.foreground or port != owner['port']):
            raise ServiceError('Already running; use restart to change port or mode.')
        if not owner and args.foreground:
            with offline(home):
                try:
                    asyncio.run(_serve(root, port, args.open))
                except ImportError:
                    message = "Install Web2 dependencies: pip install 'zero-agent[ui]'"
                    _event(root, message)
                    raise ServiceError(message) from None
                except ServiceError as exc:
                    _event(root, str(exc))
                    raise
            return 0
        owner = owner or _detach(root, port)
        _status(owner)
        if args.open:
            _notify(root, owner, 'open')
    except KeyboardInterrupt:
        print('Web2 stopped')
    except ServiceError as exc:
        print(f'Web2: {exc}', file=sys.stderr)
        return 1
    except (ConfigError, yaml.YAMLError, KeyError, TypeError, AttributeError, ValueError):
        print('Web2: check ZA_CONFIG_PATH, backend environment, BRIDGE_PORT and ownership record.',
              file=sys.stderr)
        return 1
    except (OSError, RuntimeError):
        print('Web2: check configuration, port and service directory permissions.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
