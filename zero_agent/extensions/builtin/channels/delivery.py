"""Proactive Markdown delivery to explicitly authorized private recipients."""

from __future__ import annotations

import json
import logging
import re
from uuid import NAMESPACE_URL, uuid5

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from zero_agent.extensions.builtin.channels import config, control

__all__ = ["send_report", "DeliveryBlocked", "DeliveryRetry", "DeliveryUnknown"]

_FEISHU = "https://open.feishu.cn/open-apis"
_DISCORD = "https://discord.com/api/v10"
_ALLOWLISTS = {
    "telegram": "tg_allowed_users",
    "feishu": "fs_allowed_users",
    "discord": "discord_allowed_users",
}


class DeliveryBlocked(Exception):
    """Invalid target, permission or permanent failure. Do not retry."""


class DeliveryRetry(Exception):
    """No report message was sent. A later attempt is safe."""


class DeliveryUnknown(Exception):
    """The message might have arrived. Do not replay automatically."""


def _numeric_id(value, bits: int) -> bool:
    return (type(value) is str and bool(re.fullmatch(r"[1-9][0-9]{0,19}", value))
            and int(value) < 1 << bits)


def _credentials(channel: str, account: str, recipient: str) -> tuple[str, str]:
    try:
        if not control.is_channel_linked_for_delivery(channel):
            raise DeliveryBlocked("channel_unlinked")
        keys = config.load_keys()
    except (ValueError, OSError, RecursionError):
        raise DeliveryBlocked("invalid_configuration") from None

    proxy = keys.get("proxy")
    if proxy is not None and not isinstance(proxy, str):
        raise DeliveryBlocked("invalid_configuration")
    proxy = proxy.strip() if proxy else ""
    if proxy:
        try:
            address = parse_url(requests.utils.prepend_scheme_if_needed(proxy, "http"))
        except LocationParseError:
            raise DeliveryBlocked("invalid_configuration") from None
        if (not address.host or address.port == 0
                or address.scheme not in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}):
            raise DeliveryBlocked("invalid_configuration")

    allowed = keys.get(_ALLOWLISTS[channel])
    if not isinstance(allowed, list) or not any(
        type(user) in (str, int) and str(user).strip() == recipient for user in allowed
    ):
        raise DeliveryBlocked("recipient_not_allowed")

    def required(name: str) -> str:
        value = keys.get(name)
        if not isinstance(value, str) or not value.strip():
            raise DeliveryBlocked("missing_credentials")
        return value.strip()

    if channel == "feishu":
        if required("fs_app_id") != account:
            raise DeliveryBlocked("account_mismatch")
        return required("fs_app_secret"), proxy
    if channel == "telegram":
        token = required("tg_bot_token")
        prefix, _, secret = token.partition(":")
        if prefix != account or not re.fullmatch(r"[A-Za-z0-9_-]+", secret):
            raise DeliveryBlocked("invalid_bot_account")
        return token, proxy
    token = required("discord_bot_token")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise DeliveryBlocked("invalid_bot_token")
    return token, proxy


def _request(session, method, url, *, sending=False, **kwargs) -> dict:
    # Never replay a send on ambiguous failure. Only preparation (including
    # uploading a Feishu file) can safely be repeated after losing a response.
    uncertain = DeliveryUnknown if sending else DeliveryRetry
    try:
        response = session.request(method, url, timeout=(5, 30), allow_redirects=False, **kwargs)
    except (requests.exceptions.InvalidProxyURL, requests.exceptions.InvalidSchema):
        raise DeliveryBlocked("invalid_configuration") from None
    except requests.ConnectTimeout:
        raise DeliveryRetry("connect_timeout") from None
    except (requests.RequestException, OSError, ValueError):
        raise uncertain("transport_error") from None

    status = response.status_code
    if status == 429:
        raise DeliveryRetry("rate_limited")
    if status == 408 or not 200 <= status < 500 or 300 <= status < 400:
        raise uncertain("http_inconclusive")
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    if isinstance(body, dict):
        if url.startswith(_FEISHU) and body.get("code") in (99991400, 99991401, 230020):
            raise DeliveryRetry("rate_limited")
        if body.get("ok") is False and body.get("error_code") == 429:
            raise DeliveryRetry("rate_limited")
    if status >= 400:
        raise DeliveryBlocked("request_rejected")
    if not isinstance(body, dict):
        raise uncertain("invalid_response")
    return body


def _telegram(session, token, recipient, file):
    # Telegram alone puts the credential in the URL. urllib3 otherwise emits
    # the full request path when the host enables HTTP debug logging.
    logger = logging.getLogger("urllib3.connectionpool")

    def safe_record(record):
        return token not in record.getMessage()

    logger.addFilter(safe_record)
    try:
        body = _request(
            session, "POST", f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": recipient}, files={"document": file}, sending=True,
        )
    finally:
        logger.removeFilter(safe_record)

    error = body.get("error_code")
    if body.get("ok") is False and type(error) is int and 400 <= error < 500:
        raise DeliveryBlocked("telegram_rejected")
    result = body.get("result")
    if body.get("ok") is not True or not isinstance(result, dict):
        raise DeliveryUnknown("telegram_unconfirmed")
    if "chat" in result:
        chat = result["chat"]
        if (not isinstance(chat, dict) or chat.get("type") != "private"
                or chat.get("id") != int(recipient)):
            raise DeliveryUnknown("telegram_wrong_chat")
    message_id = result.get("message_id")
    if type(message_id) is not int or message_id <= 0:
        raise DeliveryUnknown("telegram_unconfirmed")
    return str(message_id)


def _feishu_post(session, path, *, sending=False, **kwargs):
    body = _request(session, "POST", _FEISHU + path, sending=sending, **kwargs)
    code = body.get("code")
    if type(code) is not int:
        raise (DeliveryUnknown if sending else DeliveryRetry)("feishu_unconfirmed")
    if code != 0:
        raise DeliveryBlocked("feishu_rejected")
    return body


def _feishu(session, secret, account, recipient, file, key):
    auth = _feishu_post(
        session, "/auth/v3/tenant_access_token/internal",
        json={"app_id": account, "app_secret": secret},
    )
    token = auth.get("tenant_access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise DeliveryRetry("missing_tenant_token")
    session.headers["Authorization"] = f"Bearer {token}"
    upload = _feishu_post(
        session, "/im/v1/files", data={"file_type": "stream", "file_name": file[0]},
        files={"file": file},
    ).get("data")
    file_key = upload.get("file_key") if isinstance(upload, dict) else None
    if not isinstance(file_key, str) or not file_key.strip():
        raise DeliveryRetry("missing_file_key")

    if _credentials("feishu", account, recipient)[0] != secret:
        raise DeliveryBlocked("credentials_changed")
    data = _feishu_post(
        session, "/im/v1/messages", params={"receive_id_type": "open_id"}, sending=True,
        json={"receive_id": recipient, "msg_type": "file", "uuid": str(key),
              "content": json.dumps({"file_key": file_key})},
    ).get("data")
    message_id = data.get("message_id") if isinstance(data, dict) else None
    if not isinstance(message_id, str) or not re.fullmatch(r"om_[A-Za-z0-9_-]+", message_id):
        raise DeliveryUnknown("feishu_unconfirmed")
    return message_id


def _discord(session, token, account, recipient, file, key):
    session.headers["Authorization"] = f"Bot {token}"
    me = _request(session, "GET", _DISCORD + "/users/@me")
    if me.get("bot") is not True or me.get("id") != account:
        raise DeliveryBlocked("account_mismatch")
    dm = _request(session, "POST", _DISCORD + "/users/@me/channels", json={"recipient_id": recipient})
    channel_id = dm.get("id")
    users = dm.get("recipients")
    if not (
        _numeric_id(channel_id, 64) and type(dm.get("type")) is int and dm["type"] == 1
        and isinstance(users, list) and len(users) == 1
        and isinstance(users[0], dict) and users[0].get("id") == recipient
    ):
        raise DeliveryBlocked("unverified_dm")

    if _credentials("discord", account, recipient)[0] != token:
        raise DeliveryBlocked("credentials_changed")
    payload = {"nonce": key.hex[:25], "enforce_nonce": True,
               "attachments": [{"id": 0, "filename": file[0]}]}
    message = _request(
        session, "POST", f"{_DISCORD}/channels/{channel_id}/messages", sending=True,
        data={"payload_json": json.dumps(payload)}, files={"files[0]": file},
    )
    if not _numeric_id(message.get("id"), 64) or message.get("channel_id") != channel_id:
        raise DeliveryUnknown("discord_unconfirmed")
    return message["id"]


def send_report(target: dict, filename: str, content: bytes, delivery_id: str) -> str:
    """Send a private file once; only return a positively acknowledged message ID.

    The caller supplies a resolved host alias, never credentials or endpoints.
    Reuse delivery_id for retries of the same delivery only.
    """
    if (type(target) is not dict or target.keys() != {"channel", "account_id", "chat_id"}
            or any(type(v) is not str for v in target.values())):
        raise DeliveryBlocked("invalid_target")
    channel, account, recipient = target["channel"], target["account_id"], target["chat_id"]
    if channel not in _ALLOWLISTS:
        raise DeliveryBlocked("unsupported_channel")
    if channel == "feishu":
        if (not re.fullmatch(r"cli_[A-Za-z0-9_-]+", account)
                or not re.fullmatch(r"ou_[A-Za-z0-9_-]+", recipient)):
            raise DeliveryBlocked("invalid_target")
    else:
        bits = 52 if channel == "telegram" else 64
        if not _numeric_id(account, bits) or not _numeric_id(recipient, bits):
            raise DeliveryBlocked("invalid_target")
    if (type(filename) is not str or not filename.isprintable() or filename.startswith(".")
            or not filename.lower().endswith(".md") or any(c in filename for c in '/\\:"')
            or type(content) is not bytes or not content or type(delivery_id) is not str
            or not delivery_id.isprintable() or not delivery_id.strip()):
        raise DeliveryBlocked("invalid_report")

    credential, proxy = _credentials(channel, account, recipient)
    file = (filename, content, "text/markdown")
    with requests.Session() as session:
        # Never consult ambient proxies or substitute .netrc credentials.
        session.trust_env = False
        if proxy:
            session.proxies["https"] = proxy
        if channel == "telegram":
            return _telegram(session, credential, recipient, file)
        key = uuid5(NAMESPACE_URL, f"{channel}:{account}:{recipient}:{delivery_id}")
        if channel == "feishu":
            return _feishu(session, credential, account, recipient, file, key)
        return _discord(session, credential, account, recipient, file, key)
