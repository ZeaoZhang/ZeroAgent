"""渠道运行时状态：App 链接开关与凭据完整性判定.

这个模块只处理「运行时可变状态」与「是否可用」，静态元数据全部来自
:mod:`zero_agent.extensions.builtin.channels.registry`。它是旧
``bots/channel_control.py`` 的等价替代：

- 链接开关持久化在 ``temp/channel_settings.json``，损坏时默认 ``True``，
  保证老装机升级后行为不变；
- 凭据完整性按声明中的 ``required_keys`` 判定，微信额外读 ``~/.wxbot/token.json``。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Mapping

from zero_agent.extensions.builtin.channels.registry import (
    CHANNELS,
    CHANNEL_BY_ID,
    channel_specs,
)
from zero_agent.extensions.builtin.channels.registry import (
    channel_spec as _channel_spec,
)
from zero_agent.extensions.builtin.channels.spec import ChannelSpec, ConfigField

__all__ = [
    "ChannelDefinition",
    "ConfigField",
    "channel_definitions",
    "channel_definition",
    "channel_settings_path",
    "get_channel_settings",
    "is_channel_linked",
    "is_channel_linked_for_delivery",
    "set_channel_linked",
    "missing_configuration",
    "channel_is_configured",
]

# 旧模块的公开类名，保留别名让既有 import 继续可用。
ChannelDefinition = ChannelSpec

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_SETTINGS_LOCK = threading.RLock()


def channel_definitions() -> tuple[ChannelSpec, ...]:
    """Return the fixed list of bot channels in UI order."""

    return channel_specs()


def channel_definition(channel_id: str) -> ChannelSpec:
    """Return a channel definition or raise ``KeyError`` for unknown IDs."""

    key = str(channel_id or "").strip()
    if key not in CHANNEL_BY_ID:
        raise KeyError(f"unknown channel: {key or '<empty>'}")
    return _channel_spec(key)


def channel_settings_path() -> Path:
    """Return the shared JSON path used by the bridge and bot processes."""

    configured = os.environ.get("ZA_CHANNEL_SETTINGS_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_absolute() else _PROJECT_ROOT / path
    return _PROJECT_ROOT / "temp" / "channel_settings.json"


def _read_raw_settings() -> dict:
    path = channel_settings_path()
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid channel settings")
    return data


def _normalise_settings(data: Mapping) -> dict[str, dict[str, bool]]:
    settings: dict[str, dict[str, bool]] = {}
    for definition in CHANNELS:
        value = data.get(definition.id)
        if isinstance(value, dict) and isinstance(value.get("linked"), bool):
            settings[definition.id] = {"linked": value["linked"]}
    return settings


def get_channel_settings() -> dict[str, dict[str, bool]]:
    """Read valid persisted settings without applying implicit defaults."""

    with _SETTINGS_LOCK:
        try:
            return _normalise_settings(_read_raw_settings())
        except (OSError, ValueError, TypeError):
            return {}


def is_channel_linked(channel_id: str) -> bool:
    """Return whether a channel may enqueue new work in ZeroAgent.

    Missing or damaged settings intentionally default to ``True`` so existing
    bot installations keep their previous behavior.
    """

    definition = channel_definition(channel_id)
    return get_channel_settings().get(definition.id, {"linked": True})["linked"]


def is_channel_linked_for_delivery(channel_id: str) -> bool:
    """Honor the default only for unset links; surface unreadable or invalid settings."""
    definition = channel_definition(channel_id)
    with _SETTINGS_LOCK:
        data = _read_raw_settings()
    if definition.id not in data:
        return True
    value = data[definition.id]
    if not isinstance(value, dict) or not isinstance(value.get("linked"), bool):
        raise ValueError("Invalid channel link setting")
    return value["linked"]


def set_channel_linked(channel_id: str, linked: bool) -> dict[str, dict[str, bool]]:
    """Persist one channel's App-link flag and return the normalized snapshot."""

    definition = channel_definition(channel_id)
    if not isinstance(linked, bool):
        raise TypeError("linked must be a bool")

    with _SETTINGS_LOCK:
        settings = _read_raw_settings()
        current = settings.get(definition.id)
        if isinstance(current, dict):
            current["linked"] = linked
        else:
            settings[definition.id] = {"linked": linked}
        path = channel_settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temp_name = handle.name
                json.dump(settings, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            raise
        return _normalise_settings(settings)


def _wechat_token_present() -> bool:
    path = Path.home() / ".wxbot" / "token.json"
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(data, dict) and bool(str(data.get("bot_token") or "").strip())


def _value_is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (bytes, bytearray)):
        return not value.strip()
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) == 0
    return False


def missing_configuration(
    definition: ChannelSpec,
    keys: Mapping | None = None,
) -> tuple[str, ...]:
    """Return names of required values that are not configured."""

    if definition.id == "wechat":
        if not _wechat_token_present():
            return ("wechat_bot_token",)
        if keys is None:
            from zero_agent.extensions.builtin.channels.config import load_keys

            keys = load_keys()
        return () if keys.get("wechat_allowed_users") else ("wechat_allowed_users",)
    if keys is None:
        from zero_agent.extensions.builtin.channels.config import load_keys

        keys = load_keys()
    return tuple(
        key for key in definition.required_keys if _value_is_missing(keys.get(key))
    )


def channel_is_configured(
    definition: ChannelSpec,
    keys: Mapping | None = None,
) -> bool:
    """Return whether a channel has enough credentials to start."""

    return not missing_configuration(definition, keys)
