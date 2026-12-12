"""Explicit OAuth for remote MCP public clients (authorization code + PKCE)."""

from __future__ import annotations

import base64
import errno
import hashlib
from contextlib import closing, contextmanager, suppress
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import secrets
import socket
import stat
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

_LOGIN = "MCP authorization required; run zero-agent mcp login <name>."
_STORE_ERROR = "Check ownership and permissions of ~/.zeroagent/mcp-oauth (0700, files 0600)."
_TOKEN_ERROR = "MCP token exchange failed. Check OAuth settings and retry zero-agent mcp login <name>."
_TOKEN_TIMEOUT = 15
_MAX_TOKEN_RESPONSE = 64 * 1024


class _InvalidGrant(ValueError):
    """The authorization server permanently rejected this grant."""


def validate_provider(server: dict) -> dict:
    """Validate effective provider settings without opening a browser or sending requests."""
    from .mcp_http import validate_url

    oauth = server.get("oauth")
    client_id = oauth.get("clientId") if isinstance(oauth, dict) else None
    if not isinstance(client_id, str) or not client_id.strip() or not client_id.isprintable():
        raise ValueError("Configure oauth.clientId and OAuth endpoints in mcp.json.")
    scope = oauth.get("scope", "")
    if not isinstance(scope, str) or (scope and not scope.isprintable()):
        raise ValueError("Configure oauth.scope as a space-separated string.")
    for url in (server.get("url"), oauth.get("authorizationEndpoint"), oauth.get("tokenEndpoint")):
        if not isinstance(url, str):
            raise ValueError("Configure MCP url, oauth.authorizationEndpoint and oauth.tokenEndpoint.")
        validate_url(url, server)
    reserved = {
        "client_id", "redirect_uri", "response_type", "state", "resource", "scope",
        "code_challenge", "code_challenge_method", "code_verifier", "code", "grant_type",
        "client_secret", "access_token", "refresh_token",
    }
    for key in ("authorizationEndpoint", "tokenEndpoint"):
        if reserved.intersection(parse_qs(urlsplit(oauth[key]).query, keep_blank_values=True)):
            raise ValueError("Remove OAuth protocol parameters from the configured endpoints.")
    return oauth


def _authorize(oauth: dict, resource: str) -> dict:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = hashlib.sha256(verifier.encode()).digest()
    result: SimpleQueue[str | None] = SimpleQueue()

    class Callback(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            # The request target contains a one-time authorization code.
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path != "/callback" or self.headers.get("Host") != f"127.0.0.1:{listener.server_port}":
                self.send_error(404)
                return
            params = parse_qs(query, keep_blank_values=True)
            states = params.get("state", [])
            codes = params.get("code", [])
            valid = (
                len(states) == 1 and secrets.compare_digest(states[0].encode(), state.encode())
                and len(codes) == 1 and "error" not in params
            )
            code = codes[0] if valid else None
            result.put(code)
            self.send_response(200 if code else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to ZeroAgent to check login." if code else b"Login failed.")

    with HTTPServer(("127.0.0.1", 0), Callback) as listener:
        redirect = f"http://127.0.0.1:{listener.server_port}/callback"
        params = {
            "client_id": oauth["clientId"], "response_type": "code", "resource": resource,
            "redirect_uri": redirect, "state": state, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(challenge).decode().rstrip("="),
        }
        if oauth.get("scope"):
            params["scope"] = oauth["scope"]
        endpoint = oauth["authorizationEndpoint"]
        url = endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)
        worker = threading.Thread(target=listener.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            if not webbrowser.open(url):
                raise ValueError("Could not open the browser for MCP login.")
            code = result.get(timeout=120)
        except Empty:
            raise ValueError("MCP login timed out. Retry login.") from None
        finally:
            listener.shutdown()
            worker.join()
    if not code:
        raise ValueError("MCP login denied or invalid callback state. Retry login.")
    return {
        "grant_type": "authorization_code", "code": code,
        "code_verifier": verifier, "redirect_uri": redirect,
    }


def _valid_tokens(token: dict) -> bool:
    access = token.get("access_token")
    refresh = token.get("refresh_token")
    return (
        isinstance(access, str) and bool(re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", access))
        and (refresh is None or isinstance(refresh, str) and bool(re.fullmatch(r"[!-~]+", refresh)))
    )


def _token_response(endpoint: str, form: dict) -> tuple[int, bytearray]:
    """Read one bounded response; cancel the socket when the total budget expires."""
    deadline = time.monotonic() + _TOKEN_TIMEOUT
    response_queue: SimpleQueue[tuple[int, bytearray] | None] = SimpleQueue()
    cancelled = threading.Event()
    connection_socket = None

    def request() -> None:
        nonlocal connection_socket
        url = urlsplit(endpoint)
        connect = HTTPSConnection if url.scheme == "https" else HTTPConnection
        target = url.path or "/"
        if url.query:
            target += "?" + url.query
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with closing(connect(url.hostname, url.port, timeout=remaining)) as connection:
                connection.connect()
                # HTTPConnection may detach its socket when headers indicate close.
                connection_socket = connection.sock
                if cancelled.is_set() or time.monotonic() >= deadline:
                    raise TimeoutError
                connection.request("POST", target, urlencode(form), {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                })
                with connection.getresponse() as response:
                    if response.status not in (200, 400, 401):
                        raise ValueError
                    body = bytearray()
                    while chunk := response.read1(min(8192, _MAX_TOKEN_RESPONSE - len(body) + 1)):
                        if cancelled.is_set():
                            return
                        body.extend(chunk)
                        if len(body) > _MAX_TOKEN_RESPONSE:
                            raise ValueError
                    if response.length not in (None, 0):
                        raise ValueError
                    response_queue.put((response.status, body))
        except (OSError, HTTPException, ValueError):
            response_queue.put(None)

    # A DNS lookup can outlive the socket timeout. This worker never accesses
    # the grant store, so a deadline also caps time spent holding its lock.
    threading.Thread(target=request, daemon=True).start()
    try:
        result = response_queue.get(timeout=max(0, deadline - time.monotonic()))
    except Empty:
        raise TimeoutError from None
    finally:
        cancelled.set()
        sock = connection_socket
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
    if result is None or time.monotonic() >= deadline:
        raise ValueError
    return result


def _exchange(oauth: dict, resource: str, grant: dict) -> dict:
    issued = time.time()
    try:
        status, body = _token_response(oauth["tokenEndpoint"], {
            "client_id": oauth["clientId"], "resource": resource, **grant,
        })
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError
        if status in (400, 401) and data.get("error") == "invalid_grant":
            raise _InvalidGrant(_LOGIN)
        if status != 200 or "error" in data:
            raise ValueError
        if str(data.get("token_type")).lower() != "bearer" or not _valid_tokens(data):
            raise ValueError
        scope = data.get("scope", oauth.get("scope", ""))
        if not isinstance(scope, str) or (
            oauth.get("scope") and set(scope.split()) != set(oauth["scope"].split())
        ):
            raise ValueError
        expires = issued + float(data["expires_in"])
        if isinstance(data["expires_in"], bool) or not math.isfinite(expires) or expires <= time.time():
            raise ValueError
    except _InvalidGrant:
        raise
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError(_TOKEN_ERROR) from None
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", grant.get("refresh_token")),
        "expires_at": expires,
    }


def _check_private(path: Path, *, directory: bool, mask: int = 0o077) -> None:
    info = path.lstat()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(_STORE_ERROR)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(_STORE_ERROR)
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & mask):
        raise ValueError(_STORE_ERROR)


@contextmanager
def _store(home: Path, name: str, *, create: bool = False):
    # Extensions may be configured inside a workspace. Never put tokens there.
    try:
        key = json.dumps([str(home.expanduser().resolve()), name]).encode()
        root = Path.home() / ".zeroagent"
        directory = root / "mcp-oauth"
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.exists() or root.is_symlink():
            _check_private(root, directory=True, mask=0o022)
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        if directory.exists() or directory.is_symlink():
            _check_private(directory, directory=True)
        yield directory / (hashlib.sha256(key).hexdigest() + ".json")
    except (OSError, RuntimeError):
        raise ValueError(_STORE_ERROR) from None


@contextmanager
def _exclusive(path: Path):
    # Keep a stable lock across atomic replacements, including CLI logout racing refresh.
    lock = path.with_suffix(".lock")
    if lock.exists() or lock.is_symlink():
        _check_private(lock, directory=False)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock, flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
    finally:
        os.close(fd)


def _binding(path: Path, server: dict) -> str:
    settings = [path.stem, server["url"], server["oauth"]]
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def _save(path: Path, server: dict, token: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"binding": _binding(path, server), **token}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read_grant(path: Path) -> dict:
    try:
        _check_private(path, directory=False)
        token = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(token, dict) or not isinstance(token.get("binding"), str):
            raise ValueError(_LOGIN)
        # Legacy grants used only a binding. Keep their identity across the first refresh.
        generation = token.get("generation", token["binding"])
        if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", generation):
            raise ValueError(_LOGIN)
        token["generation"] = generation
        if not _valid_tokens(token) or type(token.get("expires_at")) not in (int, float):
            raise ValueError(_LOGIN)
        if not math.isfinite(token["expires_at"]):
            raise ValueError(_LOGIN)
        return token
    except (FileNotFoundError, json.JSONDecodeError, UnicodeError, OverflowError, RecursionError):
        raise ValueError(_LOGIN) from None


def _load(path: Path, server: dict) -> dict:
    token = _read_grant(path)
    if token["binding"] != _binding(path, server):
        raise ValueError(_LOGIN)
    return token


def login(home: Path, name: str, server: dict) -> None:
    """Run an interactive login. Only the explicit CLI login may call this."""
    oauth = validate_provider(server)
    with _store(home, name, create=True) as path:
        try:
            grant = _authorize(oauth, server["url"])
        except (webbrowser.Error, OSError):
            raise ValueError("Check browser and loopback access, then retry MCP login.") from None
        token = _exchange(oauth, server["url"], grant)
        with _exclusive(path):
            token["generation"] = secrets.token_hex(16)
            _save(path, server, token)


def logout(home: Path, name: str) -> None:
    """Remove local authorization even if the old provider is no longer configured."""
    with _store(home, name) as path:
        if path.parent.exists():
            with _exclusive(path):
                path.unlink(missing_ok=True)


def authorization_signature(home: Path, name: str) -> str | None:
    """Observe the local grant identity independently of token rotation."""
    try:
        with _store(home, name) as path:
            return _read_grant(path)["generation"]
    except ValueError:
        return None


def authorized(home: Path, name: str, server: dict) -> bool:
    """Report local authorization without opening a browser or making requests."""
    try:
        validate_provider(server)
        with _store(home, name) as path:
            token = _load(path, server)
            return token["expires_at"] > time.time() or bool(token.get("refresh_token"))
    except ValueError:
        return False


def access_token(home: Path, name: str, server: dict) -> str:
    """Return the bearer for one configured MCP server, never prompting."""
    oauth = validate_provider(server)
    with _store(home, name) as path:
        token = _load(path, server)
        if token["expires_at"] > time.time():
            return token["access_token"]
        with _exclusive(path):
            # A competing refresh or logout may have completed while waiting.
            token = _load(path, server)
            if token["expires_at"] > time.time():
                return token["access_token"]
            if not token.get("refresh_token"):
                raise ValueError(_LOGIN)
            grant = {"grant_type": "refresh_token", "refresh_token": token["refresh_token"]}
            try:
                fresh = _exchange(oauth, server["url"], grant)
            except _InvalidGrant:
                path.unlink(missing_ok=True)
                raise
            fresh["generation"] = token["generation"]
            _save(path, server, fresh)
            return fresh["access_token"]
