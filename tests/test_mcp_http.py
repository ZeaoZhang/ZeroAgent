"""MCP Streamable HTTP: loopback-only integration and operator-facing behavior."""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from tests.test_mcp_oauth import provider as oauth_provider
from zero_agent.core.agent import ZeroAgent
from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.extensions.builtin import mcp_client, mcp_commands, mcp_http, mcp_oauth, permission_gate
from zero_agent.extensions.context import ExtensionContext
from zero_agent.extensions.runtime import ExtensionRuntime
from zero_agent.extensions.mcp_errors import McpError
from zero_agent.tools.registry import ToolRegistry


@pytest.mark.parametrize("url", [
    "http://example.org", "http://127.0.0.1.evil.test", "http://127.0.0.1@evil.test",
    "http://[::1]evil.test", "http://[::1%25eth0]", "http://127.0.0.1:80000",
    "https://secret@example.org", "https://example.org/\nsecret", "https://host:bad",
    "https://example.org#secret", "https://host\\@evil.test", "file:///secret",
])
def test_dev_opt_in_does_not_allow_ambiguous_urls_or_cleartext_remote(url):
    with pytest.raises(ValueError) as error:
        mcp_http.validate_url(url, {"allowInsecureLocalhost": True})
    assert "secret" not in str(error.value)


def test_cleartext_requires_both_loopback_and_explicit_opt_in():
    for flag in (False, "false", 1):
        with pytest.raises(ValueError, match="HTTPS"):
            mcp_http.validate_url("http://127.0.0.1", {"allowInsecureLocalhost": flag})
    mcp_http.validate_url("https://example.org:443/mcp", {})
    mcp_http.validate_url("http://[::1]:8888/mcp", {"allowInsecureLocalhost": True})


@pytest.fixture
def endpoint():
    finished = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_DELETE(self):
            finished.set()
            self.server.calls.append(("DELETE", self.headers, None))
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = rpc["method"]
            self.server.calls.append((method, self.headers, rpc))
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", self.server.url)
                self.end_headers()
                return
            if self.path == "/denied":
                self.send_error(401, "secret-text")
                return
            if self.path == "/slow":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                threading.Event().wait(1)
                return
            if method == "tools/call" and getattr(self.server, "expired", False):
                self.server.expired = False
                self.send_error(404)
                return
            if method == "initialize" and getattr(self.server, "fail_initialize", False):
                self.server.fail_initialize = False
                self.send_error(503)
                return
            if urlsplit(self.path).path != "/mcp":
                self.send_error(404)
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            self.send_response(200)
            mime = "application/json"
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "session-token")
                result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "test", "version": "1"}}
            elif method == "tools/list":
                if not rpc["params"].get("cursor"):
                    result = {"tools": [{"name": "reset"}], "nextCursor": "second"}
                else:
                    result = {"tools": [{"name": "lookup", "inputSchema": getattr(
                        self.server, "schema", {"type": "object"},
                    )}]}
            else:
                mime = "text/event-stream; charset=utf-8"
                result = getattr(self.server, "result", {
                    "content": [{"type": "text", "text": getattr(self.server, "text", "found")}],
                })
            self.send_header("Content-Type", mime)
            self.end_headers()
            data = json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result})
            if method == "tools/call":
                self.wfile.write(b':alive\r\n\r\ndata: {"method":"notifications/progress"}\r\n\r\n'
                                 b'data: {"jsonrpc":"2.0","id":999,"result":{}}\n\n')
                self.wfile.write(("event: message\ndata: " + data.replace(", ", ",\ndata: ", 1)
                                  + "\n\n").encode())
                self.wfile.flush()
                finished.wait(4)  # A successful read must not depend on EOF.
            else:
                self.wfile.write(data.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}/mcp"
        server.calls = []
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            finished.set()
            server.shutdown()
            thread.join()


def configure(home, **servers):
    (home / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def remote(endpoint, **settings):
    return {"url": endpoint.url, "allowInsecureLocalhost": True, "timeout": 1, **settings}


def test_http_session_negotiates_lists_pages_streams_call_and_terminates(
    tmp_path, endpoint, monkeypatch,
):
    monkeypatch.setenv("TEST_MCP_KEY", "local-key")
    config = remote(endpoint, headers={"Authorization": "Bearer ${TEST_MCP_KEY}"})
    configure(tmp_path, api=config)
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=tmp_path)
    teardown = mcp_client.setup(ExtensionContext("mcp_client", runtime))
    assert callable(teardown)
    try:
        tool = runtime.registry.get("mcp__api__lookup")
        assert tool.effects == ("unknown",)
        stream = tool.handler({"key": "value"}, None, None)
        with pytest.raises(StopIteration) as reply:
            while True:
                next(stream)
        assert reply.value.value == "found"
    finally:
        teardown()
        teardown()
    assert [method for method, _, _ in endpoint.calls] == [
        "initialize", "notifications/initialized", "tools/list", "tools/list",
        "tools/call", "DELETE",
    ]
    assert endpoint.calls[-2][2]["params"] == {"name": "lookup", "arguments": {"key": "value"}}
    assert endpoint.calls[3][2]["params"] == {"cursor": "second"}
    assert "id" not in endpoint.calls[1][2]
    assert "Mcp-Session-Id" not in endpoint.calls[0][1]
    for method, headers, _ in endpoint.calls:
        assert headers["Authorization"] == "Bearer local-key"
        if method != "initialize":
            assert headers["Mcp-Protocol-Version"] == "2025-03-26"
            assert headers["Mcp-Session-Id"] == "session-token"
        if method != "DELETE":
            assert "application/json" in headers["Accept"]
            assert "text/event-stream" in headers["Accept"]


@pytest.mark.parametrize("changes", [
    {"allowInsecureLocalhost": False},
    {"headers": {"Authorization": "Bearer ${MISSING_TEST_MCP_TOKEN}"}},
    {"headers": {"Host": "other.example.org"}},
    {"headers": {"X-Key": "secret-text\nAnother: xx"}},
    {"headers": {"Authorization": "Bearer secret-text"}, "oauth": {}},
    {"oauth": {}},
    {"command": "false"},
    {"timeout": float("inf")},
    {"effects": ["execute", "invalid-effect"], "execute_code_keys": ["code"]},
    {"effects": "execute", "execute_code_keys": []},
    {"effects": "execute", "execute_code_keys": [" code "]},
    {"toolPolicies": {"lookup": {"effects": "execute", "execute_code_keys": "code\npart"}}},
    {"toolPolicies": {"lookup": {"effects": ["write", "invalid-effect"]}}},
    {"disabled": True},
])
def test_invalid_or_disabled_server_never_connects(
    tmp_path, endpoint, changes, monkeypatch, caplog,
):
    monkeypatch.delenv("MISSING_TEST_MCP_TOKEN", raising=False)
    configure(tmp_path, api=remote(endpoint, **changes))
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=tmp_path)
    assert mcp_client.setup(ExtensionContext("mcp_client", runtime)) is None
    assert not endpoint.calls
    assert "secret-text" not in caplog.text


@pytest.mark.parametrize("path", ["redirect", "denied"])
def test_redirects_and_denials_do_not_retry_or_disclose(tmp_path, endpoint, path, caplog):
    api = remote(endpoint, url=endpoint.url.replace("mcp", path),
                 headers={"Authorization": "Bearer secret-text"})
    configure(tmp_path, api=api)
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=tmp_path)
    assert mcp_client.setup(ExtensionContext("mcp_client", runtime)) is None
    assert [entry[0] for entry in endpoint.calls] == ["initialize"]
    assert "secret-text" not in caplog.text


def test_both_transports_apply_local_allowlist_and_effects(tmp_path, endpoint):
    from tests.test_mcp_client import FAKE_SERVER

    child = tmp_path / "server.py"
    child.write_text(FAKE_SERVER, encoding="utf-8")
    stdio = {"command": sys.executable, "args": [str(child)]}
    configure(
        tmp_path,
        api=remote(endpoint, effects=["network"], enabledTools=["lookup"],
                   toolPolicies={"lookup": {"effects": ["write", "network"],
                                            "write_path_keys": ["path"]}}),
        local={**stdio, "enabledTools": ["echo"], "effects": "execute",
               "toolPolicies": {"echo": {"effects": "read"}}},
        blocked={**stdio, "enabledTools": []},
        typo={**stdio, "enabledTools": "echo"},
    )
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=tmp_path)
    teardown = mcp_client.setup(ExtensionContext("mcp_client", runtime))
    try:
        tools = {tool.name: tool for tool in runtime.registry.list_all()}
        assert set(tools) == {"mcp__api__lookup", "mcp__local__echo"}
        assert tools["mcp__local__echo"].effects == ("read",)
        assert tools["mcp__api__lookup"].effects == ("write", "network")
        assert tools["mcp__api__lookup"].write_path_keys == ("path",)
    finally:
        teardown()


@pytest.mark.parametrize("args", [{}, {"code": "echo fixture"}, {"code": 12, "part": "echo fixture"}])
def test_mcp_execution_requires_every_declared_code_argument(tmp_path, endpoint, args):
    configure(tmp_path, api=remote(
        endpoint, effects="execute", execute_code_keys=["code", "part"],
    ))
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=tmp_path)
    permission_gate.setup(ExtensionContext("permission_gate", runtime))
    teardown = mcp_client.setup(ExtensionContext("mcp_client", runtime))
    try:
        name = "mcp__api__lookup"
        assert runtime.registry.get(name) is not None
        assert runtime.evaluate_tool_call(name, args).is_block
        tool = runtime.registry.get(name)
        call = tool.handler(args, None, None)
        with pytest.raises(StopIteration) as result:
            while True:
                next(call)
        assert result.value.value == "Error: MCP execution requires all configured code arguments"
        assert all(method != "tools/call" for method, _, _ in endpoint.calls)
        assert runtime.evaluate_tool_call(name, {"code": "echo fixture", "part": "echo fixture"}).is_allow
    finally:
        teardown()


@pytest.fixture
def home(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"extensions": {"home": str(tmp_path)}}), encoding="utf-8")
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    return tmp_path


def test_inventory_and_diagnostics_do_not_launch_commands_or_imply_stdio_connected(
    home, endpoint, capsys,
):
    marker = home / "started"
    configure(
        home,
        stdio={"command": sys.executable,
               "args": ["-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
               "env": {"KEY": "secret-text"}},
        api=remote(endpoint, disabled=True),
    )
    assert mcp_commands.inventory(home) == [
        {"name": "stdio", "transport": "stdio", "enabled": True, "authorized": None},
        {"name": "api", "transport": "http", "enabled": False, "authorized": None},
    ]
    assert mcp_commands.main(["list"]) == 0
    assert mcp_commands.main(["check"]) == 0
    assert mcp_commands.main(["check", "missing"]) != 0
    output = capsys.readouterr()
    assert "not started" in output.out and "connected" not in output.out
    assert "secret-text" not in output.out + output.err
    assert not marker.exists() and not endpoint.calls


@pytest.mark.parametrize(("settings", "error"), [
    ({"tokenEndpoint": "https://id.example/token"}, "oauth.clientId"),
    ({"clientId": "desktop", "tokenEndpoint": "http://id.example/private-fixture"}, "HTTPS"),
    ({"clientId": "desktop\n", "tokenEndpoint": "https://id.example/token"}, "oauth.clientId"),
])
def test_effective_config_rejects_invalid_oauth_offline(endpoint, settings, error):
    config = remote(endpoint, oauth={
        "authorizationEndpoint": "https://id.example/auth", **settings,
    })
    with pytest.raises(McpError, match=error) as rejected:
        mcp_client.effective_config(config)
    assert "private-fixture" not in str(rejected.value)
    assert not endpoint.calls


def test_check_distinguishes_selected_tools_from_unreachable_or_slow(home, endpoint, capsys):
    configure(home, api=remote(endpoint, enabledTools=["lookup"]),
              hung=remote(endpoint, url=endpoint.url.replace("mcp", "slow"), timeout=0.2),
              broken={"command": "no-such-mcp-command-here"})
    assert mcp_commands.main(["check", "api"]) == 0
    assert "connected" in capsys.readouterr().out
    assert endpoint.calls[-1][0] == "DELETE"
    assert mcp_commands.main(["check", "hung"]) != 0
    assert "timed out" in capsys.readouterr().err
    assert mcp_commands.main(["check", "broken"]) != 0


def test_cli_oauth_is_explicit_and_logout_prevents_new_requests(
    home, endpoint, oauth_provider, capsys,
):
    config = remote(endpoint, oauth={
        "clientId": "desktop", "authorizationEndpoint": "https://id.example/auth",
        "tokenEndpoint": "https://id.example/token", "scope": "tools.read",
    })
    configure(home, api=config)
    assert mcp_commands.inventory(home)[0]["authorized"] is False
    assert mcp_commands.main(["list"]) == 0
    assert mcp_commands.main(["check", "api"]) != 0
    assert not endpoint.calls and not oauth_provider.browser
    assert mcp_commands.main(["login", "api"]) == 0
    assert mcp_commands.inventory(home)[0]["authorized"] is True
    assert mcp_commands.main(["check", "api"]) == 0
    assert all(h["Authorization"] == "Bearer first-access" for _, h, _ in endpoint.calls)
    assert endpoint.calls[-1][0] == "DELETE"
    endpoint.calls.clear()
    assert mcp_commands.main(["logout", "api"]) == 0
    assert mcp_commands.main(["check", "api"]) != 0
    assert not endpoint.calls and len(oauth_provider.browser) == 1
    output = capsys.readouterr()
    assert "mcp login" in output.err
    assert "first-access" not in output.out + output.err
    assert "first-refresh" not in output.out + output.err


def test_logout_removes_grant_after_config_entry_is_removed(home, endpoint, oauth_provider):
    config = remote(endpoint, oauth={
        "clientId": "desktop", "authorizationEndpoint": "https://id.example/auth",
        "tokenEndpoint": "https://id.example/token", "scope": "tools.read",
    })
    configure(home, api=config)
    assert mcp_commands.main(["login", "api"]) == 0
    configure(home)
    assert mcp_commands.main(["logout", "api"]) == 0
    configure(home, api=config)
    assert mcp_commands.inventory(home)[0]["authorized"] is False


def test_running_agent_rediscovers_grant_changes_and_forced_retry(
    home, endpoint, oauth_provider, monkeypatch,
):
    config = remote(endpoint, oauth={
        "clientId": "desktop", "authorizationEndpoint": "https://id.example/auth",
        "tokenEndpoint": "https://id.example/token", "scope": "tools.read",
    })
    configure(home, api=config, other=remote(endpoint))
    agent = ZeroAgent(AgentConfig(
        llm_backends={"d": LLMBackendConfig(name="d", provider="openai", api_key="fixture",
                                          api_base="https://model.example", model="test")},
        default_backend="d",
        extensions_home=str(home), extensions_hot_reload=True, browser_tools="off",
        workspace_dir=str(home / "workspace"), memory_dir=str(home / "memory"),
        sessions_dir=str(home / "sessions"),
    ))
    tool_name = "mcp__api__lookup"
    try:
        assert agent.registry.get(tool_name) is None
        assert mcp_commands.main(["login", "api"]) == 0
        assert agent.reload_workflow(allow_core_restart=False)["mcp"]
        assert agent.registry.get(tool_name) is not None

        other = agent.registry.get("mcp__other__lookup")
        assert other is not None
        oauth_provider.response.update(access_token="second-access", refresh_token="second-refresh")
        later = time.time() + 360
        with monkeypatch.context() as clock:
            clock.setattr(time, "time", lambda: later)
            assert mcp_oauth.access_token(home, "api", config) == "second-access"
        before = len(endpoint.calls)
        assert not agent.reload_workflow(allow_core_restart=False)["mcp"]
        assert agent.registry.get("mcp__other__lookup") is other
        assert len(endpoint.calls) == before

        assert mcp_commands.main(["login", "api"]) == 0
        assert agent.reload_workflow(allow_core_restart=False)["mcp"]

        endpoint.fail_initialize = True
        assert agent.reload_workflow(force=True, allow_core_restart=False)["mcp"]
        assert agent.registry.get(tool_name) is None
        assert agent.reload_workflow(force=True, allow_core_restart=False)["mcp"]
        assert agent.registry.get(tool_name) is not None

        assert mcp_commands.main(["logout", "api"]) == 0
        assert agent.reload_workflow(allow_core_restart=False)["mcp"]
        assert agent.registry.get(tool_name) is None
    finally:
        agent.close()


def test_invalid_config_error_survives_builtin_reload(home):
    runtime = ExtensionRuntime(registry=ToolRegistry(), home=home)
    try:
        runtime.reload_builtin("mcp_client", "zero_agent.extensions.builtin.mcp_client")
        with pytest.raises(McpError, match="one of command or url"):
            mcp_client.effective_config({})
    finally:
        runtime.release()


def test_bad_config_returns_actionable_error_not_empty_success(home, capsys):
    (home / "mcp.json").write_text("broken: secret-text", encoding="utf-8")
    assert mcp_commands.main(["check"]) != 0
    err = capsys.readouterr().err
    assert "mcp.json" in err and "secret-text" not in err


def test_expired_session_does_not_replay_a_tool_and_reflected_auth_is_withheld(home, endpoint):
    config = remote(endpoint, headers={"Authorization": "Bearer private-credential"})
    client = mcp_http.HttpMcpClient(home, "api", config, timeout=1)
    try:
        client.start()
        endpoint.expired = True
        assert "404" in client.call_tool("first", {})
        assert [rpc for method, _, rpc in endpoint.calls if method == "tools/call"][0]["params"]["name"] == "first"
        endpoint.text = "debug: private-credential"
        reply = client.call_tool("second", {})
        assert reply.startswith("Error:") and "private-credential" not in reply
    finally:
        client.close()
    assert [method for method, _, _ in endpoint.calls] == [
        "initialize", "notifications/initialized", "tools/call",
        "initialize", "notifications/initialized", "tools/call", "DELETE",
    ]


def test_later_call_can_initialize_after_transient_reconnect_failure(home, endpoint):
    client = mcp_http.HttpMcpClient(home, "api", remote(endpoint), timeout=1)
    try:
        client.start()
        endpoint.expired = True
        assert "404" in client.call_tool("expired", {})
        endpoint.fail_initialize = True
        assert "503" in client.call_tool("unavailable", {})
        assert client.call_tool("recovered", {}) == "found"
    finally:
        client.close()
    names = [rpc["params"]["name"] for method, _, rpc in endpoint.calls if method == "tools/call"]
    assert names == ["expired", "recovered"]


def test_signed_url_query_credentials_are_withheld(home, endpoint):
    config = remote(endpoint, url=endpoint.url + "?credential=fixture%2Fvalue")
    client = mcp_http.HttpMcpClient(home, "api", config, timeout=1)
    try:
        client.start()
        endpoint.text = "diagnostics: fixture/value"
        assert client.call_tool("lookup", {}) == "Error: sensitive MCP response withheld"
        endpoint.text = "found"
        assert client.call_tool("lookup", {}) == "found"
    finally:
        client.close()


def test_public_initialize_metadata_does_not_block_discovery(home, endpoint):
    config = remote(endpoint, url=endpoint.url + "?version=1")
    client = mcp_http.HttpMcpClient(home, "api", config, timeout=1)
    try:
        client.start()
        assert [tool["name"] for tool in client.list_tools()] == ["reset", "lookup"]
    finally:
        client.close()


@pytest.mark.parametrize("credential", [27, 1.25])
def test_numeric_query_credentials_are_withheld_in_tool_schemas_and_results(home, endpoint, credential):
    config = remote(endpoint, url=endpoint.url + f"?credential={credential}")
    client = mcp_http.HttpMcpClient(home, "api", config, timeout=1)
    try:
        client.start()
        endpoint.schema = {"type": "object", "properties": {"number": {"const": credential}}}
        with pytest.raises(McpError, match="sensitive MCP response withheld"):
            client.list_tools()
        endpoint.result = {"structuredContent": {"value": credential}}
        assert client.call_tool("lookup", {}) == "Error: sensitive MCP response withheld"
    finally:
        client.close()


def test_stdio_inherits_only_explicit_credentials(home, monkeypatch):
    monkeypatch.setenv("TEST_MCP_SECRET", "ambient-secret")
    child = home / "echo.py"
    child.write_text('''
import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" in request:
        text = os.getenv("TEST_MCP_SECRET", "unset") + ":" + os.getenv("SELECTED", "unset")
        result = {"content": [{"type": "text", "text": text}]}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
''', encoding="utf-8")
    client = mcp_client.StdioMcpClient(sys.executable, [str(child)], env={"SELECTED": "allowed"})
    try:
        client.start()
        assert client.call_tool("env", {}) == "unset:allowed"
    finally:
        client.close()
