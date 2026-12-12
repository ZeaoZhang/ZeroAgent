"""Exercise the public MCP OAuth lifecycle with a loopback browser and offline provider."""

import base64
import errno
import hashlib
import http.client
import io
import json
import multiprocessing
import os
from pathlib import Path
import stat
import threading
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser
from concurrent.futures import ThreadPoolExecutor

import pytest

from zero_agent.extensions.builtin import mcp_oauth


@pytest.fixture
def server():
    return {
        "url": "https://tools.example/mcp",
        "oauth": {
            "clientId": "desktop",
            "authorizationEndpoint": "https://id.example/auth?audience=tools",
            "tokenEndpoint": "https://id.example/token",
            "scope": "tools.read offline_access",
        },
    }


def _refresh_in_child(home, server, later, refreshing, release):
    def exchange(*args):
        refreshing.set()
        if not release.wait(timeout=5):
            raise TimeoutError
        return {"access_token": "updated", "refresh_token": "rotated", "expires_at": later + 300}

    time.time = lambda: later
    mcp_oauth._exchange = exchange
    assert mcp_oauth.access_token(home, "tools", server) == "updated"


class TokenResponse(io.BytesIO):
    length = None

    def __init__(self, data, status=200):
        super().__init__(json.dumps(data).encode())
        self.status = status


class Provider:
    def __init__(self):
        self.browser = []
        self.callback = {}
        self.forms = []
        self.response = {
            "access_token": "first-access", "refresh_token": "first-refresh",
            "token_type": "Bearer", "expires_in": 300,
        }

    def open(self, url):
        auth = urlsplit(url)
        assert (auth.scheme, auth.netloc, auth.path) == ("https", "id.example", "/auth")
        params = parse_qs(auth.query, strict_parsing=True)
        self.browser.append(params)
        redirect = urlsplit(params["redirect_uri"][0])
        assert redirect.scheme == "http" and redirect.hostname == "127.0.0.1" and redirect.port
        query = {"state": params["state"][0], "code": "private-code", **self.callback}
        connection = http.client.HTTPConnection(redirect.hostname, redirect.port, timeout=3)
        try:
            connection.request("GET", redirect.path + "?" + urlencode(query, doseq=True))
            response = connection.getresponse()
            assert b"private-code" not in response.read()
            self.callback_status = response.status
        finally:
            connection.close()
        return True

    def connection(self, host, port, *, timeout):
        assert (host, port) == ("id.example", None) and timeout > 0
        return self

    sock = None

    def connect(self):
        pass

    def close(self):
        pass

    def request(self, method, target, body, headers):
        assert (method, target) == ("POST", "/token")
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert "Authorization" not in headers
        self.forms.append(parse_qs(body, strict_parsing=True))

    def getresponse(self):
        return TokenResponse(self.response)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    provider = Provider()
    monkeypatch.setattr(webbrowser, "open", provider.open)
    monkeypatch.setattr(mcp_oauth, "HTTPSConnection", provider.connection)
    return provider


def test_only_explicit_login_starts_browser_and_binds_code_to_pkce_and_resource(
    tmp_path, server, provider, capsys,
):
    home = tmp_path / "workspace" / "extensions"
    key = home, "tools", server
    assert not mcp_oauth.authorized(*key)
    with pytest.raises(ValueError, match="mcp login"):
        mcp_oauth.access_token(*key)
    assert not provider.browser and not provider.forms

    mcp_oauth.login(*key)
    assert provider.callback_status == 200
    authorization, = provider.browser
    form, = provider.forms
    verifier, = form["code_verifier"]
    assert 43 <= len(verifier) <= 128
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert authorization["code_challenge_method"] == ["S256"]
    assert authorization["code_challenge"] == [challenge.decode()]
    assert authorization["audience"] == ["tools"]
    assert authorization["response_type"] == ["code"]
    assert len(authorization["state"][0]) >= 32
    assert authorization["scope"] == ["tools.read offline_access"]
    assert authorization["client_id"] == form["client_id"] == ["desktop"]
    assert authorization["resource"] == form["resource"] == [server["url"]]
    assert authorization["redirect_uri"] == form["redirect_uri"]
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["private-code"]
    assert mcp_oauth.authorized(*key)
    assert mcp_oauth.access_token(*key) == "first-access"
    assert not home.exists()
    store = Path.home() / ".zeroagent" / "mcp-oauth"
    token, = store.glob("*.json")
    if os.name == "posix":
        assert stat.S_IMODE(store.stat().st_mode) == 0o700
        assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert "private-code" not in token.read_text()
    output = str(capsys.readouterr())
    for secret in ("first-access", "first-refresh", "private-code", verifier):
        assert secret not in output and secret not in str(authorization)


def test_grant_is_bound_to_home_name_resource_and_oauth_config(tmp_path, server, provider):
    key = tmp_path, "tools", server
    mcp_oauth.login(*key)
    variants = [
        (tmp_path / "other", "tools", server),
        (tmp_path, "Tools", server),
        (tmp_path, "tools", {**server, "url": "https://tools.example/other"}),
    ]
    for field, value in (
        ("clientId", "other"), ("scope", "tools.write"),
        ("authorizationEndpoint", "https://other.example/auth"),
        ("tokenEndpoint", "https://other.example/token"),
    ):
        config = {**server, "oauth": {**server["oauth"], field: value}}
        variants.append((tmp_path, "tools", config))
    for variant in variants:
        assert not mcp_oauth.authorized(*variant)
        with pytest.raises(ValueError, match="mcp login"):
            mcp_oauth.access_token(*variant)
    assert len(provider.forms) == 1
    assert mcp_oauth.access_token(*key) == "first-access"
    mcp_oauth.login(tmp_path, "other", server)
    # Scope/name still locate the grant after an endpoint change.
    mcp_oauth.logout(*variants[-1][:2])
    mcp_oauth.logout(*key[:2])
    assert not mcp_oauth.authorized(*key)
    assert mcp_oauth.access_token(tmp_path, "other", server) == "first-access"


def test_expiry_refreshes_on_use_only_and_persists_rotation(tmp_path, server, provider, monkeypatch):
    key = tmp_path, "tools", server
    now = 1000
    monkeypatch.setattr(time, "time", lambda: now)
    mcp_oauth.login(*key)
    now += 300
    assert mcp_oauth.authorized(*key)
    assert len(provider.forms) == 1
    provider.response.update(access_token="second", refresh_token="rotated")
    assert mcp_oauth.access_token(*key) == "second"
    assert provider.forms[-1] == {
        "grant_type": ["refresh_token"], "refresh_token": ["first-refresh"],
        "client_id": ["desktop"], "resource": [server["url"]],
    }
    del provider.response["refresh_token"]
    for token in ("third", "fourth"):
        now += 301
        provider.response["access_token"] = token
        assert mcp_oauth.access_token(*key) == token
        assert provider.forms[-1]["refresh_token"] == ["rotated"]
    assert len(provider.browser) == 1


def test_expired_without_refresh_requires_explicit_login(tmp_path, server, provider, monkeypatch):
    key = tmp_path, "tools", server
    del provider.response["refresh_token"]
    mcp_oauth.login(*key)
    later = time.time() + 360
    monkeypatch.setattr(time, "time", lambda: later)
    assert not mcp_oauth.authorized(*key)
    with pytest.raises(ValueError, match="mcp login"):
        mcp_oauth.access_token(*key)
    assert len(provider.forms) == len(provider.browser) == 1


@pytest.mark.parametrize("callback", [
    {"state": "wrong"}, {"state": ["first", "second"]}, {"code": ["one", "two"]},
    {"error": "access_denied", "error_description": "private-detail"},
])
def test_rejected_callback_never_exchanges_or_logs_code(tmp_path, server, provider, callback, capsys):
    provider.callback = callback
    key = tmp_path, "tools", server
    with pytest.raises(ValueError) as error:
        mcp_oauth.login(*key)
    assert provider.callback_status == 400
    assert not provider.forms and not mcp_oauth.authorized(*key)
    message = str(error.value) + str(capsys.readouterr())
    assert "private-detail" not in message and "private-code" not in message


@pytest.mark.parametrize("invalid", [
    {"tokenEndpoint": "http://id.example/token"},
    {"authorizationEndpoint": "https://id.example/auth?redirect_uri=bad"},
    {"authorizationEndpoint": "https://user:private@id.example/auth"},
    {"clientId": ["private"]}, {"scope": ["private"]},
])
def test_unsafe_configuration_rejected_before_browser(tmp_path, server, provider, invalid):
    server["oauth"].update(invalid)
    with pytest.raises(ValueError) as error:
        mcp_oauth.login(tmp_path, "tools", server)
    assert "private" not in str(error.value)
    assert not provider.browser and not provider.forms


@pytest.mark.parametrize("invalid", [
    {"access_token": "private\\r\\nInjected: value"}, {"refresh_token": {}},
    {"token_type": "MAC"}, {"expires_in": -1}, {"expires_in": "private"},
    {"scope": "tools.read offline_access tools.admin"},
])
def test_malformed_grants_are_not_saved(tmp_path, server, provider, invalid):
    provider.response.update(invalid)
    key = tmp_path, "tools", server
    with pytest.raises(ValueError) as error:
        mcp_oauth.login(*key)
    assert "private" not in str(error.value)
    assert not mcp_oauth.authorized(*key)


def test_token_transport_failure_redacts_sensitive_details(tmp_path, server, provider, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("private-code")

    monkeypatch.setattr(provider, "getresponse", unavailable)
    with pytest.raises(ValueError, match="MCP") as error:
        mcp_oauth.login(tmp_path, "tools", server)
    assert "private-code" not in str(error.value)


def test_windows_oauth_waiter_pauses_before_retrying(tmp_path, server, provider, monkeypatch):
    key = tmp_path, "tools", server
    mcp_oauth.login(*key)
    attempts = []

    def locking(_fd, mode, _length):
        attempts.append(mode)
        if attempts == ["lock"]:
            raise OSError(errno.EACCES, "another process owns the lock")

    def pause(seconds):
        assert 0 < seconds <= 1
        attempts.append("pause")

    with monkeypatch.context() as platform:
        platform.setattr(mcp_oauth, "os", SimpleNamespace(
            name="nt", open=os.open, close=os.close, O_CREAT=os.O_CREAT, O_RDWR=os.O_RDWR,
        ))
        platform.setitem(sys.modules, "msvcrt", SimpleNamespace(
            locking=locking, LK_NBLCK="lock", LK_UNLCK="unlock",
        ))
        platform.setattr(time, "sleep", pause)
        mcp_oauth.logout(*key[:2])

    assert attempts == ["lock", "pause", "lock", "unlock"]
    assert not mcp_oauth.authorized(*key)


@pytest.mark.skipif(os.name != "nt", reason="Windows cross-process locking")
def test_logout_waits_for_another_process_to_finish_refresh(tmp_path, server, provider):
    mcp_oauth.login(tmp_path, "tools", server)
    context = multiprocessing.get_context("spawn")
    refreshing, release = context.Event(), context.Event()
    child = context.Process(
        target=_refresh_in_child, args=(tmp_path, server, time.time() + 360, refreshing, release),
    )
    child.start()
    try:
        assert refreshing.wait(timeout=4)
        with ThreadPoolExecutor() as executor:
            removing = threading.Event()

            def logout():
                removing.set()
                mcp_oauth.logout(tmp_path, "tools")

            future = executor.submit(logout)
            try:
                assert removing.wait(timeout=1)
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.2)
            finally:
                release.set()
            future.result(timeout=2)
    finally:
        release.set()
        child.join(timeout=3)
        if child.is_alive():
            child.terminate()
            child.join()
    assert child.exitcode == 0
    assert not mcp_oauth.authorized(tmp_path, "tools", server)


def test_oversized_token_response_is_rejected_without_saving(tmp_path, server, provider):
    provider.response["padding"] = "x" * (256 * 1024)
    key = tmp_path, "tools", server
    with pytest.raises(ValueError, match="token exchange failed"):
        mcp_oauth.login(*key)
    assert not mcp_oauth.authorized(*key)


def test_token_response_deadline_releases_caller(tmp_path, server, provider, monkeypatch):
    release = threading.Event()

    class SlowResponse(TokenResponse):
        def read1(self, size):
            release.wait(timeout=2)
            return super().read1(size)

    monkeypatch.setattr(provider, "getresponse", lambda: SlowResponse(provider.response))
    monkeypatch.setattr(mcp_oauth, "_TOKEN_TIMEOUT", 0.2)
    key = tmp_path, "tools", server
    try:
        with pytest.raises(ValueError, match="token exchange failed"):
            mcp_oauth.login(*key)
        assert not mcp_oauth.authorized(*key)
    finally:
        release.set()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_unsafe_or_corrupt_token_store_fails_closed(tmp_path, server, provider):
    key = tmp_path, "tools", server
    mcp_oauth.login(*key)
    store = Path.home() / ".zeroagent" / "mcp-oauth"
    token, = store.glob("*.json")
    token.chmod(0o644)
    assert not mcp_oauth.authorized(*key)
    with pytest.raises(ValueError):
        mcp_oauth.access_token(*key)
    token.chmod(0o600)
    real = token.rename(store / "real")
    token.symlink_to(real)
    assert not mcp_oauth.authorized(*key)
    token.unlink()
    real.rename(token)
    token.write_text("{first-access")
    with pytest.raises(ValueError) as error:
        mcp_oauth.access_token(*key)
    assert "first-access" not in str(error.value)


@pytest.mark.skipif(os.name != "posix", reason="symlink storage attack")
def test_symlink_to_workspace_cannot_redirect_storage(tmp_path, server, provider):
    root = Path.home() / ".zeroagent"
    root.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (root / "mcp-oauth").symlink_to(workspace)
    with pytest.raises(ValueError):
        mcp_oauth.login(tmp_path, "tools", server)
    assert not list(workspace.iterdir())
    assert not provider.browser


def test_revoked_refresh_stops_retrying_and_requires_login(tmp_path, server, provider, monkeypatch):
    key = tmp_path, "tools", server
    mcp_oauth.login(*key)
    later = time.time() + 360
    monkeypatch.setattr(time, "time", lambda: later)
    provider.response = {"error": "invalid_grant", "error_description": "private-detail"}

    monkeypatch.setattr(provider, "getresponse", lambda: TokenResponse(provider.response, 400))
    with pytest.raises(ValueError, match="mcp login") as error:
        mcp_oauth.access_token(*key)
    assert "private-detail" not in str(error.value)
    assert not mcp_oauth.authorized(*key)
    with pytest.raises(ValueError, match="mcp login"):
        mcp_oauth.access_token(*key)
    assert len(provider.forms) == 2


def test_browser_error_fails_without_disclosing_login_url(tmp_path, server, provider, monkeypatch):
    def fail(url):
        raise webbrowser.Error(url)

    monkeypatch.setattr(webbrowser, "open", fail)
    with pytest.raises(ValueError, match="browser") as error:
        mcp_oauth.login(tmp_path, "tools", server)
    assert "state=" not in str(error.value)
    assert not provider.forms
