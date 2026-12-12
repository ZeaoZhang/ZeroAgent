"""Synchronous Streamable HTTP transport for an explicitly configured MCP endpoint."""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from zero_agent.extensions.mcp_errors import McpError

from .mcp_client import McpClient, _content_items

_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
_MAX_RESPONSE = 8 * 1024 * 1024
_RESERVED = {
    "accept", "accept-encoding", "connection", "content-length", "content-type",
    "expect", "host", "mcp-protocol-version", "mcp-session-id", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}


def validate_url(url: str, server: dict) -> None:
    """Validate before resolving credentials. Never include the URL in errors."""
    try:
        if not isinstance(url, str) or re.search(r"[^!-~]|[\\#]", url):
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname
        if not host or not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?", parts.netloc):
            raise ValueError
        if parts.port == 0:
            raise ValueError
        if parts.scheme == "https":
            return
        if (parts.scheme == "http" and server.get("allowInsecureLocalhost") is True
                and ipaddress.ip_address(host).is_loopback):
            return
    except ValueError:
        pass
    raise ValueError("MCP requires HTTPS (HTTP only for explicit loopback development)")


def validate_server(server: dict) -> None:
    validate_url(server.get("url"), server)
    headers = server.get("headers", {})
    if not isinstance(headers, dict):
        raise McpError("invalid MCP headers")
    seen = set(_RESERVED)
    if "oauth" in server:
        from .mcp_oauth import validate_provider

        try:
            validate_provider(server)
        except ValueError as exc:
            raise McpError(str(exc)) from None
        seen.add("authorization")
    for key, value in headers.items():
        if (not re.fullmatch(r"[A-Za-z0-9-]+", key) or key.lower() in seen
                or not isinstance(value, str) or not value or value != value.strip()
                or not re.fullmatch(r"[ -~]+", value)
                or (key.lower() == "authorization" and value.lower() in {"basic", "bearer"})):
            raise McpError("invalid MCP header or missing environment variable")
        seen.add(key.lower())


def _messages(response: http.client.HTTPResponse, deadline: float):
    """Bound even a never-ending stream of heartbeats; don't wait for SSE EOF."""
    mime = response.headers.get_content_type()
    if mime not in ("application/json", "text/event-stream"):
        raise McpError("unsupported MCP response type")
    pending = bytearray()
    data = []
    size = 0
    while chunk := response.read1(65536):
        if time.monotonic() > deadline:
            raise TimeoutError
        size += len(chunk)
        if size > _MAX_RESPONSE:
            raise McpError("MCP response too large")
        if mime == "text/event-stream" and b"\n" not in chunk:
            pending.extend(chunk)
            continue
        pending.extend(chunk)
        if mime == "application/json":
            continue
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                # The server may prime a resumable stream with empty data.
                if any(data):
                    yield json.loads(b"\n".join(data))
                data.clear()
    if mime == "application/json":
        yield json.loads(pending)


class HttpMcpClient(McpClient):
    """One logical session; no redirects, ambient proxies, cookies or .netrc."""

    def __init__(self, home: Path, name: str, server: dict, timeout: float):
        super().__init__()
        validate_server(server)
        self._home = home
        self._name = name
        self._server = server
        self._url = urlsplit(server["url"])
        self._configured_secrets = set(getattr(server, "sensitive_values", ()))
        # Parameter names are provider-specific. Treat every non-empty query
        # value as sensitive, in both encoded and decoded form.
        self._configured_secrets.update(value for _, value in parse_qsl(self._url.query) if value)
        for field in self._url.query.split("&"):
            _, _, value = field.partition("=")
            if value:
                self._configured_secrets.add(value)
        self._configured_secrets.update(
            unquote(value) for value in tuple(self._configured_secrets)
        )
        self._timeout = timeout
        self._protocol = None
        self._session = None
        self._expired = False
        self._next_id = 0

    def start(self) -> None:
        with self._lock:
            if self._protocol:
                return
            reconnecting = self._expired
            self._expired = False
            try:
                result = self._request("initialize", {
                    "protocolVersion": _PROTOCOLS[0], "capabilities": {},
                    "clientInfo": {"name": "zeroagent", "version": "0.2.0"},
                })
                version = result.get("protocolVersion")
                if version not in _PROTOCOLS:
                    raise McpError("unsupported MCP protocol version")
                self._protocol = version
                self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except Exception:
                self.close()
                self._expired = reconnecting
                raise

    def close(self) -> None:
        with self._lock:
            try:
                if self._session:
                    self._send(None)
            except McpError:
                # Session termination is optional (the server may return 405).
                pass
            finally:
                self._session = self._protocol = None
                self._expired = False

    def _request(self, method: str, params: dict) -> dict:
        if self._expired:
            # Renew only on a subsequent request, never replay a side effect.
            self.start()
        if not self._protocol and method != "initialize":
            raise McpError("MCP session not initialized")
        self._next_id += 1
        return self._send({"jsonrpc": "2.0", "method": method, "params": params,
                           "id": self._next_id})

    def _headers(self) -> dict:
        headers = {"Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json", **self._server.get("headers", {})}
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if "oauth" in self._server:
            from .mcp_oauth import access_token

            try:
                token = access_token(self._home, self._name, self._server)
                if not token or not re.fullmatch(r"[!-~]+", token):
                    raise ValueError
            except ValueError:
                raise McpError("OAuth unavailable; run zero-agent mcp login <name>") from None
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _send(self, rpc: dict | None) -> dict:
        headers = self._headers()
        url = self._url
        target = url.path or "/"
        if url.query:
            target += "?" + url.query
        connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        timeout = self._timeout if rpc else min(self._timeout, 2)
        deadline = time.monotonic() + timeout
        try:
            with closing(connect(url.hostname, url.port, timeout=timeout)) as conn:
                body = json.dumps(rpc).encode() if rpc else None
                conn.request("POST" if rpc else "DELETE", target, body, headers)
                with conn.getresponse() as response:
                    if not 200 <= response.status < 300:
                        if response.status == 404 and self._session:
                            self._session = self._protocol = None
                            self._expired = True
                        if response.status in (401, 403) and "oauth" in self._server:
                            raise McpError(f"MCP HTTP {response.status}; run zero-agent mcp login <name>")
                        raise McpError(f"MCP HTTP {response.status}")
                    if not rpc or "id" not in rpc:
                        return {}
                    if rpc["method"] == "initialize":
                        session = response.getheader("Mcp-Session-Id")
                        if session is not None and not re.fullmatch(r"[!-~]{1,2048}", session):
                            raise McpError("invalid MCP session ID")
                        self._session = session
                    for message in _messages(response, deadline):
                        if (not isinstance(message, dict) or "method" in message
                                or type(message.get("id")) is not int or message["id"] != rpc["id"]):
                            continue
                        result = message.get("result")
                        if message.get("jsonrpc") != "2.0" or "error" in message or not isinstance(result, dict):
                            raise McpError("MCP request failed")
                        method = rpc["method"]
                        if method in ("tools/list", "tools/call"):
                            self._check_reflection(method, result, headers)
                        return result
        except TimeoutError:
            raise McpError("MCP request timed out") from None
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise McpError("MCP connection failed or invalid response") from None
        raise McpError("missing matching MCP response")

    def _check_reflection(self, method: str, result: dict, headers: dict) -> None:
        """Do not forward reflected credentials into tool schemas or model output."""
        secrets = self._configured_secrets.copy()
        if self._session:
            secrets.add(self._session)
        for key, value in headers.items():
            if key in self._server.get("headers", {}) or key.lower() in ("authorization", "mcp-session-id"):
                secrets.add(value)
                if key.lower() == "authorization":
                    secrets.add(value.split()[-1])

        def reflected(value) -> bool:
            if type(value) in (int, float):
                value = json.dumps(value)
            if isinstance(value, str):
                return any(secret == value or (len(secret) >= 4 and secret in value)
                           for secret in secrets)
            if isinstance(value, list):
                return any(reflected(item) for item in value)
            if isinstance(value, dict):
                return any(reflected(k) or reflected(v) for k, v in value.items())
            return False

        if not secrets:
            return
        if method == "tools/list":
            tools = result.get("tools")
            exposed = ("name", "description", "inputSchema")
            if isinstance(tools, list) and any(
                isinstance(tool, dict) and any(reflected(tool.get(key)) for key in exposed)
                for tool in tools
            ):
                raise McpError("sensitive MCP response withheld")
            return

        # The renderer falls back to the whole result only when it has no content items.
        has_content = False
        for _, value in _content_items(result):
            has_content = True
            if reflected(value):
                raise McpError("sensitive MCP response withheld")
        if not has_content and reflected(result):
            raise McpError("sensitive MCP response withheld")
