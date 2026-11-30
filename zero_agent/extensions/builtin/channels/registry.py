"""受支持渠道的声明表.

只放静态数据：新增一个渠道 = 在这里加一条 :class:`ChannelSpec`，然后提供
对应的 provider 模块。前端、配置读写、子进程管理都从这张表派生，不再各自
维护一份渠道清单。
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from zero_agent.extensions.builtin.channels.spec import ChannelSpec, ConfigField

__all__ = [
    "CHANNELS",
    "CHANNEL_BY_ID",
    "channel_specs",
    "channel_spec",
]

CHANNELS: Tuple[ChannelSpec, ...] = (
    ChannelSpec(
        id="wechat",
        label="微信",
        source="wechat",
        module="wechat_app.py",
        required_keys=("wechat_allowed_users",),
        config_fields=(
            ConfigField(
                key="wechat_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="WECHAT_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="wecom",
        label="企业微信",
        source="wecom",
        module="wecom_app.py",
        required_keys=("wecom_bot_id", "wecom_secret", "wecom_allowed_users"),
        config_fields=(
            ConfigField(
                key="wecom_bot_id",
                label="Bot ID",
                kind="text",
                required=True,
                env_name="WECOM_BOT_ID",
            ),
            ConfigField(
                key="wecom_secret",
                label="Secret",
                kind="secret",
                required=True,
                env_name="WECOM_SECRET",
            ),
            ConfigField(
                key="wecom_welcome_message",
                label="Welcome Message",
                kind="text",
                env_name="WECOM_WELCOME_MESSAGE",
            ),
            ConfigField(
                key="wecom_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="WECOM_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="dingtalk",
        label="钉钉",
        source="dingtalk",
        module="dingtalk_app.py",
        required_keys=(
            "dingtalk_client_id",
            "dingtalk_client_secret",
            "dingtalk_allowed_users",
        ),
        config_fields=(
            ConfigField(
                key="dingtalk_client_id",
                label="Client ID",
                kind="text",
                required=True,
                env_name="DINGTALK_CLIENT_ID",
            ),
            ConfigField(
                key="dingtalk_client_secret",
                label="Client Secret",
                kind="secret",
                required=True,
                env_name="DINGTALK_CLIENT_SECRET",
            ),
            ConfigField(
                key="dingtalk_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="DINGTALK_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="qq",
        label="QQ",
        source="qq",
        module="qq_app.py",
        required_keys=("qq_app_id", "qq_app_secret", "qq_allowed_users"),
        config_fields=(
            ConfigField(
                key="qq_app_id",
                label="App ID",
                kind="text",
                required=True,
                env_name="QQ_APP_ID",
            ),
            ConfigField(
                key="qq_app_secret",
                label="App Secret",
                kind="secret",
                required=True,
                env_name="QQ_APP_SECRET",
            ),
            ConfigField(
                key="qq_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="QQ_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="feishu",
        label="飞书",
        source="feishu",
        module="feishu_app.py",
        required_keys=("fs_app_id", "fs_app_secret", "fs_allowed_users"),
        config_fields=(
            ConfigField(
                key="fs_app_id",
                label="App ID",
                kind="text",
                required=True,
                env_name="FS_APP_ID",
            ),
            ConfigField(
                key="fs_app_secret",
                label="App Secret",
                kind="secret",
                required=True,
                env_name="FS_APP_SECRET",
            ),
            ConfigField(
                key="fs_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="FS_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="telegram",
        label="Telegram",
        source="telegram",
        module="telegram_app.py",
        required_keys=("tg_bot_token", "tg_allowed_users"),
        config_fields=(
            ConfigField(
                key="tg_bot_token",
                label="Bot Token",
                kind="secret",
                required=True,
                env_name="TG_BOT_TOKEN",
            ),
            ConfigField(
                key="tg_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="TG_ALLOWED_USERS",
            ),
        ),
    ),
    ChannelSpec(
        id="discord",
        label="Discord",
        source="discord",
        module="discord_app.py",
        required_keys=("discord_bot_token", "discord_allowed_users"),
        config_fields=(
            ConfigField(
                key="discord_bot_token",
                label="Bot Token",
                kind="secret",
                required=True,
                env_name="DISCORD_BOT_TOKEN",
            ),
            ConfigField(
                key="discord_allowed_users",
                label="Allowed Users",
                kind="list",
                required=True,
                env_name="DISCORD_ALLOWED_USERS",
            ),
        ),
    ),
)

CHANNEL_BY_ID: Dict[str, ChannelSpec] = {spec.id: spec for spec in CHANNELS}


def channel_specs() -> Tuple[ChannelSpec, ...]:
    """按界面展示顺序返回全部渠道声明."""
    return CHANNELS


def channel_spec(channel_id: str) -> ChannelSpec:
    """按 id 取渠道声明.

    Args:
        channel_id: 渠道标识.

    Returns:
        对应的 :class:`ChannelSpec`.

    Raises:
        KeyError: 渠道标识未知或为空.
    """
    key = str(channel_id or "").strip()
    try:
        return CHANNEL_BY_ID[key]
    except KeyError as exc:
        raise KeyError(f"unknown channel: {key or '<empty>'}") from exc


def find_spec(channel_id: str) -> Optional[ChannelSpec]:
    """按 id 取渠道声明，未知时返回 ``None``（不抛异常）."""
    return CHANNEL_BY_ID.get(str(channel_id or "").strip())
