"""把渠道声明派生成前端设置面板.

前端不认识任何具体渠道：它只渲染 :class:`~zero_agent.extensions.events.UiPanel`。
所以面板也在这里从 :mod:`registry` 派生，新增渠道不需要动前端、也不需要动
这个文件。

本模块是纯函数，不持有状态，也不 import 扩展体系之外的代码。
"""

from __future__ import annotations

from typing import Tuple

from zero_agent.extensions.builtin.channels.registry import CHANNELS, ChannelSpec
from zero_agent.extensions.events import UiAction, UiField, UiPanel

__all__ = ["channel_panels", "panel_for", "field_kind_map"]

# ``ConfigField.kind`` → ``UiField.type``。前端只认后者，前者是配置文件的
# 历史叫法，保留映射避免两套词汇表分叉。
_FIELD_TYPES = {
    "text": "text",
    "secret": "password",
    "list": "list",
}


def field_kind_map() -> dict:
    """返回 ``ConfigField.kind`` 到 ``UiField.type`` 的只读映射副本."""

    return dict(_FIELD_TYPES)


def _fields_for(spec: ChannelSpec) -> Tuple[UiField, ...]:
    """把一个渠道的凭据字段转成前端可渲染字段."""

    return tuple(
        UiField(
            key=field.key,
            label=field.label,
            type=_FIELD_TYPES.get(field.kind, "text"),
            required=field.required,
            hint=field.env_name or "",
            secret=field.kind == "secret",
        )
        for field in spec.config_fields
    )


def _panel_for(spec: ChannelSpec, order: int) -> UiPanel:
    """构造单个渠道面板.

    操作按钮固定三项：保存配置、启动、停止。它们不写在字段里，因为三者
    都不是「配置值」，而是对渠道子进程的动作；前端把点击结果回传给
    ``ui:<id>`` 服务的 ``actions`` 分派。
    """

    return UiPanel(
        id=spec.id,
        label=spec.label,
        description=f"{spec.label} 渠道凭据与运行控制",
        fields=_fields_for(spec),
        actions=(
            UiAction(id="save", label="保存"),
            UiAction(id="start", label="启动"),
            UiAction(
                id="stop",
                label="停止",
                confirm=f"停止 {spec.label} 渠道？正在处理的消息会中断。",
            ),
        ),
        mount="channels",
        order=order,
    )


def channel_panels() -> Tuple[UiPanel, ...]:
    """返回全部渠道面板，顺序与 :data:`registry.CHANNELS` 一致."""

    return tuple(
        _panel_for(spec, order=order)
        for order, spec in enumerate(CHANNELS, start=10)
    )


def panel_for(channel_id: str) -> UiPanel:
    """返回指定渠道的面板；未知渠道抛 ``KeyError``."""

    from zero_agent.extensions.builtin.channels.registry import channel_spec

    spec = channel_spec(channel_id)
    order = next(i for i, item in enumerate(CHANNELS, start=10) if item.id == spec.id)
    return _panel_for(spec, order)
