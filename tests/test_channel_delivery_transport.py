"""Report delivery at the public send_report / prepared HTTP request boundary."""

from __future__ import annotations

import logging
import json
import re
import traceback
from email.parser import BytesParser
from email.policy import default

import pytest
import requests

from zero_agent.extensions.builtin.channels import control, delivery

TG = {"channel": "telegram", "account_id": "123", "chat_id": "456"}
FS = {"channel": "feishu", "account_id": "cli_reports", "chat_id": "ou_alice"}
DC = {"channel": "discord", "account_id": "123", "chat_id": "456"}
CONTENT = "# 每日报告\n\nReport body".encode()


@pytest.fixture
def http(tmp_path, monkeypatch):
    monkeypatch.setenv("ZA_BOT_CONFIG_PATH", str(tmp_path / "bots.yaml"))
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(tmp_path / "links.json"))
    monkeypatch.delenv("BOT_PROXY", raising=False)
    monkeypatch.setenv("TG_BOT_TOKEN", "123:private-token")
    monkeypatch.setenv("TG_ALLOWED_USERS", "*,456")
    monkeypatch.setenv("FS_APP_ID", "cli_reports")
    monkeypatch.setenv("FS_APP_SECRET", "private-secret")
    monkeypatch.setenv("FS_ALLOWED_USERS", "ou_alice")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "private-token")
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "456")
    calls, replies = [], []

    def respond(adapter, request, **kwargs):
        assert kwargs["timeout"] and kwargs["verify"]
        assert not kwargs.get("proxies")
        calls.append(request)
        if not replies:
            pytest.fail("unexpected HTTP request")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        response = requests.Response()
        response.status_code, body = reply
        response.url = request.url
        response.request = request
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        if response.status_code == 307:
            response.headers["Location"] = "https://invalid.example/redirect"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", respond)
    return calls, replies


def send(target, delivery_id="delivery-1"):
    return delivery.send_report(target, "report.md", CONTENT, delivery_id)


def parts(request):
    header = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
    message = BytesParser(policy=default).parsebytes(header + request.body)
    return {part.get_param("name", header="Content-Disposition"): part for part in message.iter_parts()}


def assert_report(part):
    assert part.get_filename() == "report.md"
    assert part.get_content_type() == "text/markdown"
    assert part.get_payload(decode=True) == CONTENT


def test_telegram_sends_private_markdown_document_and_returns_acked_id(http):
    calls, replies = http
    replies.append((200, {"ok": True, "result": {"message_id": 42, "chat": {"id": 456, "type": "private"}}}))
    assert send(TG) == "42"
    request, = calls
    assert request.method == "POST"
    assert request.url == "https://api.telegram.org/bot123:private-token/sendDocument"
    fields = parts(request)
    assert fields["chat_id"].get_payload() == "456"
    assert_report(fields["document"])


def test_telegram_suppresses_token_in_http_debug_logging(http, monkeypatch, caplog):
    real_send = requests.adapters.HTTPAdapter.send

    def noisy_send(adapter, request, **kwargs):
        logging.getLogger("urllib3.connectionpool").debug("POST %s", request.path_url)
        return real_send(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", noisy_send)
    http[1].append((200, {"ok": True, "result": {"message_id": 1}}))
    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        assert send(TG) == "1"
    assert "private-token" not in caplog.text


@pytest.mark.parametrize("target", [
    None, [], {}, {"channel": "telegram", "chat_id": "456"},
    dict(TG, url="https://invalid.example"), dict(TG, channel="wechat"),
    dict(TG, channel=["telegram"]), dict(TG, account_id=123), dict(TG, account_id="124"),
    dict(TG, chat_id=456), dict(TG, chat_id=""), dict(TG, chat_id="0"),
    dict(TG, chat_id="-100123"), dict(TG, chat_id="0456"), dict(TG, chat_id="@public"),
    dict(TG, chat_id="４５６"), dict(TG, chat_id="456\n"), dict(TG, chat_id="*"),
    dict(FS, account_id="cli_other"), dict(FS, chat_id="oc_group"),
    dict(FS, chat_id="ou_bad/other"), dict(FS, chat_id="ou_"),
    dict(DC, account_id=""), dict(DC, chat_id="456/messages"),
])
def test_bad_target_blocked_even_when_listed(http, monkeypatch, target):
    if isinstance(target, dict):
        for variable in ("TG_ALLOWED_USERS", "FS_ALLOWED_USERS", "DISCORD_ALLOWED_USERS"):
            monkeypatch.setenv(variable, str(target.get("chat_id")))
    with pytest.raises(delivery.DeliveryBlocked):
        send(target)
    assert not http[0]


@pytest.mark.parametrize(("target", "variable"), [
    (TG, "TG_ALLOWED_USERS"), (FS, "FS_ALLOWED_USERS"), (DC, "DISCORD_ALLOWED_USERS"),
])
def test_link_and_explicit_user_required_on_every_call(http, monkeypatch, target, variable):
    control.set_channel_linked(target["channel"], False)
    with pytest.raises(delivery.DeliveryBlocked):
        send(target)
    control.set_channel_linked(target["channel"], True)
    for allowed in ("", "*", f"*,{target['chat_id']}0"):
        monkeypatch.setenv(variable, allowed)
        with pytest.raises(delivery.DeliveryBlocked):
            send(target)
    assert not http[0]


@pytest.mark.parametrize("contents", ["{", "[]", '{"telegram": {"linked": "false"}}'])
def test_invalid_link_settings_block_delivery_but_keep_inbound_default(http, contents):
    control.channel_settings_path().write_text(contents)
    assert control.is_channel_linked("telegram")
    with pytest.raises(delivery.DeliveryBlocked, match="invalid_configuration"):
        send(TG)
    assert not http[0]


def test_unreadable_link_settings_block_delivery_but_keep_inbound_default(http, monkeypatch):
    from pathlib import Path

    path = control.channel_settings_path()
    path.write_text('{"telegram": {"linked": false}}')
    open_path = Path.open

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("link settings unreadable")
        return open_path(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)
    assert control.is_channel_linked("telegram")
    with pytest.raises(delivery.DeliveryBlocked, match="invalid_configuration"):
        send(TG)
    assert not http[0]


def test_explicit_bot_proxy_applies_to_delivery_without_ambient_proxy(http, tmp_path, monkeypatch):
    path = tmp_path / "bots.yaml"
    path.write_text("bots:\n  proxy: http://configured.example:8000\n")
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.example:9000")
    respond = requests.adapters.HTTPAdapter.send
    observed = []

    def inspect_proxy(adapter, request, **kwargs):
        observed.append(requests.utils.select_proxy(request.url, kwargs.pop("proxies", {})))
        return respond(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", inspect_proxy)
    http[1].extend([(200, {"ok": True, "result": {"message_id": 1}})] * 3)
    assert send(TG) == "1"
    monkeypatch.setenv("BOT_PROXY", "http://override.example:8001")
    assert send(TG) == "1"
    path.unlink()
    monkeypatch.delenv("BOT_PROXY")
    assert send(TG) == "1"
    assert observed == ["http://configured.example:8000", "http://override.example:8001", None]


@pytest.mark.parametrize("target", [TG, FS, DC])
@pytest.mark.parametrize("proxy", ["http://", "ftp://proxy.example", "http://proxy.example:bad"])
def test_invalid_proxy_blocks_delivery_before_transport(http, monkeypatch, target, proxy):
    monkeypatch.setenv("BOT_PROXY", proxy)
    with pytest.raises(delivery.DeliveryBlocked, match="invalid_configuration"):
        send(target)
    assert not http[0]


def test_reload_file_credentials_and_allowlist(http, tmp_path, monkeypatch):
    monkeypatch.delenv("TG_BOT_TOKEN")
    monkeypatch.delenv("TG_ALLOWED_USERS")
    config = tmp_path / "bots.yaml"
    config.write_text("bots:\n  tg_bot_token: '123:token'\n  tg_allowed_users: [456]\n")
    http[1].append((200, {"ok": True, "result": {"message_id": 1}}))
    assert send(TG) == "1"
    for bad_config in (
        "tg_bot_token: '123:token'\ntg_allowed_users: '1456'",
        "tg_bot_token: '123:token/path'\ntg_allowed_users: [456]",
        "tg_bot_token: '124:token'\ntg_allowed_users: [456]",
        "tg_allowed_users: [456]",
        "tg_bot_token: [private-secret",
    ):
        config.write_text(bad_config)
        with pytest.raises(delivery.DeliveryBlocked):
            send(TG)
    assert len(http[0]) == 1


@pytest.mark.parametrize(("name", "content", "key"), [
    ("report.txt", CONTENT, "id"), ("../report.md", CONTENT, "id"),
    ("a\\report.md", CONTENT, "id"), ("bad\r\nname.md", CONTENT, "id"),
    ("report.md", "", "id"), ("report.md", b"", "id"), ("report.md", CONTENT, " "),
])
def test_invalid_report_never_sent(http, name, content, key):
    with pytest.raises(delivery.DeliveryBlocked):
        delivery.send_report(TG, name, content, key)
    assert not http[0]


@pytest.mark.parametrize(("reply", "failure"), [
    (requests.ConnectTimeout("private-token"), delivery.DeliveryRetry),
    (requests.ReadTimeout("private-token"), delivery.DeliveryUnknown),
    (requests.ConnectionError("private-token"), delivery.DeliveryUnknown),
    ((429, b"private-token"), delivery.DeliveryRetry),
    ((200, {"ok": False, "error_code": 429}), delivery.DeliveryRetry),
    ((401, {"description": "private-token"}), delivery.DeliveryBlocked),
    ((200, {"ok": False, "error_code": 403}), delivery.DeliveryBlocked),
    ((413, b""), delivery.DeliveryBlocked),
    ((307, b""), delivery.DeliveryUnknown),
    ((502, b""), delivery.DeliveryUnknown),
    ((200, b"private-token"), delivery.DeliveryUnknown),
    ((200, []), delivery.DeliveryUnknown),
    ((200, {"result": {"message_id": 42}}), delivery.DeliveryUnknown),
    ((200, {"ok": True, "result": {}}), delivery.DeliveryUnknown),
    ((200, {"ok": True, "result": {"message_id": True}}), delivery.DeliveryUnknown),
    ((200, {"ok": True, "result": {"message_id": 0}}), delivery.DeliveryUnknown),
    ((200, {"ok": True, "result": {"message_id": 42, "chat": {"id": 999}}}), delivery.DeliveryUnknown),
])
def test_final_send_errors_are_sanitized_and_never_replayed(http, reply, failure):
    calls, replies = http
    replies.append(reply)
    with pytest.raises(failure) as error:
        send(TG)
    assert re.fullmatch("[a-z_]+", str(error.value))
    assert "private-token" not in "".join(traceback.format_exception(error.value))
    assert len(calls) == 1


FS_TOKEN = (200, {"code": 0, "tenant_access_token": "private-access"})
FS_UPLOAD = (200, {"code": 0, "data": {"file_key": "file_key1"}})
FS_ACK = (200, {"code": 0, "data": {"message_id": "om_123"}})


def test_feishu_uploads_stream_and_sends_file_to_open_id_with_stable_uuid(http):
    calls, replies = http
    uuids = []
    for key in ("delivery-1", "delivery-1", "delivery-2"):
        replies.extend([FS_TOKEN, FS_UPLOAD, FS_ACK])
        assert send(FS, key) == "om_123"
        auth, upload, message = calls[-3:]
        assert auth.method == upload.method == message.method == "POST"
        base = "https://open.feishu.cn/open-apis"
        assert auth.url == base + "/auth/v3/tenant_access_token/internal"
        assert json.loads(auth.body) == {"app_id": "cli_reports", "app_secret": "private-secret"}
        assert upload.url == base + "/im/v1/files"
        assert upload.headers["Authorization"] == message.headers["Authorization"] == "Bearer private-access"
        fields = parts(upload)
        assert fields["file_type"].get_payload() == "stream"
        assert fields["file_name"].get_payload() == "report.md"
        assert_report(fields["file"])
        assert message.url == base + "/im/v1/messages?receive_id_type=open_id"
        data = json.loads(message.body)
        assert data["receive_id"] == "ou_alice"
        assert data["msg_type"] == "file"
        assert json.loads(data["content"]) == {"file_key": "file_key1"}
        assert 0 < len(data["uuid"]) <= 50
        uuids.append(data["uuid"])
    assert uuids[0] == uuids[1] != uuids[2]


@pytest.mark.parametrize(("steps", "failure"), [
    ([(200, {"code": 10003, "msg": "private-secret"})], delivery.DeliveryBlocked),
    ([(200, {"code": 0})], delivery.DeliveryRetry),
    ([FS_TOKEN, requests.ReadTimeout("private-access")], delivery.DeliveryRetry),
    ([FS_TOKEN, (503, b"")], delivery.DeliveryRetry),
    ([FS_TOKEN, (200, {"code": 0, "data": {}})], delivery.DeliveryRetry),
    ([FS_TOKEN, (403, b"")], delivery.DeliveryBlocked),
    ([FS_TOKEN, FS_UPLOAD, (200, {"code": 99991400})], delivery.DeliveryRetry),
    ([FS_TOKEN, FS_UPLOAD, (200, {"code": 230001})], delivery.DeliveryBlocked),
    ([FS_TOKEN, FS_UPLOAD, requests.ReadTimeout("private-access")], delivery.DeliveryUnknown),
    ([FS_TOKEN, FS_UPLOAD, (200, {"code": 0, "data": {}})], delivery.DeliveryUnknown),
    ([FS_TOKEN, FS_UPLOAD, (200, {"data": {"message_id": "om_123"}})], delivery.DeliveryUnknown),
])
def test_feishu_distinguishes_preparation_from_ambiguous_send(http, steps, failure):
    http[1].extend(steps)
    with pytest.raises(failure) as error:
        send(FS)
    assert len(http[0]) == len(steps)
    assert "private-" not in "".join(traceback.format_exception(error.value))


DC_ME = (200, {"id": "123", "bot": True})
DC_DM = (200, {"id": "789", "type": 1, "recipients": [{"id": "456"}]})


def test_discord_checks_authenticated_bot_opens_dm_and_sends_with_enforced_nonce(http):
    calls, replies = http
    nonces = []
    for key in ("delivery-1", "delivery-1", "delivery-2"):
        replies.extend([DC_ME, DC_DM, (200, {"id": "987", "channel_id": "789"})])
        assert send(DC, key) == "987"
        me, dm, message = calls[-3:]
        base = "https://discord.com/api/v10"
        assert me.method == "GET" and me.url == base + "/users/@me"
        assert dm.method == message.method == "POST"
        assert dm.url == base + "/users/@me/channels"
        assert json.loads(dm.body) == {"recipient_id": "456"}
        assert message.url == base + "/channels/789/messages"
        for request in (me, dm, message):
            assert request.headers["Authorization"] == "Bot private-token"
        fields = parts(message)
        assert_report(fields["files[0]"])
        data = json.loads(fields["payload_json"].get_payload())
        assert data["enforce_nonce"] is True
        assert 0 < len(data["nonce"]) <= 25
        nonces.append(data["nonce"])
    assert nonces[0] == nonces[1] != nonces[2]


@pytest.mark.parametrize(("steps", "failure"), [
    ([(200, {"id": "124", "bot": True})], delivery.DeliveryBlocked),
    ([(200, {"id": "123", "bot": False})], delivery.DeliveryBlocked),
    ([DC_ME, requests.ConnectionError()], delivery.DeliveryRetry),
    ([DC_ME, (200, dict(DC_DM[1], type=3))], delivery.DeliveryBlocked),
    ([DC_ME, (200, dict(DC_DM[1], recipients=[{"id": "457"}]))], delivery.DeliveryBlocked),
    ([DC_ME, (200, dict(DC_DM[1], id="../other"))], delivery.DeliveryBlocked),
    ([DC_ME, DC_DM, (403, {"code": 50007})], delivery.DeliveryBlocked),
    ([DC_ME, DC_DM, (200, {"id": "987", "channel_id": "999"})], delivery.DeliveryUnknown),
    ([DC_ME, DC_DM, (200, {"id": ""})], delivery.DeliveryUnknown),
])
def test_discord_never_uses_unverified_accounts_or_group_channels(http, steps, failure):
    http[1].extend(steps)
    with pytest.raises(failure):
        send(DC)
    assert len(http[0]) == len(steps)
