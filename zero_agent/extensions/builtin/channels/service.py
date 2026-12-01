"""渠道运行时服务：把声明、配置与进程控制编排成前端可调用的服务.

前端只与 ``runtime.services`` 里的两个约定打交道：

* ``services["channels"]`` → 本模块的 :class:`ChannelService`，提供全量状态与启停；
* ``services["ui:<channel_id>"]`` → 单个渠道面板的 ``read`` / ``write`` / ``actions``。

读取凭据在 :mod:`config`，进程生命周期在 :mod:`supervisor`，本模块只做编排与错误
归一化，因此新增渠道不需要改这里：状态行、面板服务、启停全部从
:data:`registry.CHANNELS` 派生。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from zero_agent.extensions.builtin.channels import config as channel_config
from zero_agent.extensions.builtin.channels import control as channel_control
from zero_agent.extensions.builtin.channels import supervisor
from zero_agent.extensions.builtin.channels.registry import CHANNELS
from zero_agent.extensions.builtin.channels.spec import ChannelSpec

__all__ = [
    "ChannelService",
    "channel_service",
    "panel_service",
    "register_services",
]


def _config_error_category(error: Exception) -> str:
    """把配置异常归一到前端可展示的分类，避免泄露路径细节."""

    message = str(error).lower()
    if "parse" in message:
        return "config source parse error"
    if "path" in message:
        return "config source path error"
    if "bots section" in message:
        return "config source structure error"
    return "config source error"


class ChannelService:
    """渠道状态的唯一来源，并转发启停到 :mod:`supervisor`."""

    def __init__(self, specs: Tuple[ChannelSpec, ...] = CHANNELS) -> None:
        self._specs: Tuple[ChannelSpec, ...] = tuple(specs)

    @property
    def specs(self) -> Tuple[ChannelSpec, ...]:
        """参与管理的渠道声明，顺序与面板一致."""

        return self._specs

    def spec(self, channel_id: str) -> ChannelSpec:
        """按 ID 返回声明；未知渠道抛 ``KeyError``."""

        for spec in self._specs:
            if spec.id == channel_id:
                return spec
        raise KeyError(f"unknown channel: {channel_id}")

    def running(self) -> Dict[str, List[int]]:
        """返回正在运行的渠道子进程，按服务键分组."""

        return supervisor.running_channels(self._specs)

    def statuses(self) -> List[dict]:
        """返回每个渠道的非敏感状态行（不含任何凭据值）."""

        running = self.running()
        settings = channel_control.get_channel_settings()
        rows: List[dict] = []
        for spec in self._specs:
            service_name = supervisor.channel_service_name(spec)
            pids = running.get(service_name) or []
            config_error: Optional[str] = None
            try:
                configured = channel_control.channel_is_configured(spec)
            except channel_config.ChannelConfigError as exc:
                configured = False
                config_error = _config_error_category(exc)
            row = {
                "id": spec.id,
                "label": spec.label,
                "module": service_name,
                "source": spec.source,
                "configured": configured,
                "requiredKeys": list(spec.required_keys),
                "running": bool(pids),
                "pid": pids[0] if pids else None,
                "linked": settings.get(spec.id, {}).get("linked", True),
            }
            if config_error:
                row["configError"] = config_error
            rows.append(row)
        return rows

    def status(self, channel_id: str) -> Optional[dict]:
        """返回单个渠道的状态行；未知渠道返回 ``None``."""

        for row in self.statuses():
            if row["id"] == channel_id:
                return row
        return None

    def start(self, channel_id: str) -> Tuple[bool, str]:
        """启动一个已配置的渠道；未配置时给出缺失字段名."""

        try:
            spec = self.spec(channel_id)
        except KeyError as exc:
            return False, str(exc)
        with supervisor.start_lock(spec):
            try:
                missing = channel_control.missing_configuration(spec)
            except channel_config.ChannelConfigError as exc:
                return False, f"配置读取失败: {_config_error_category(exc)}"
            if missing:
                return False, f"{spec.label} 未配置: {', '.join(missing)}"
            return supervisor.start_channel_process(spec)

    def stop(self, channel_id: str) -> Tuple[bool, str]:
        """停止该渠道的全部进程（含子进程）."""

        try:
            spec = self.spec(channel_id)
        except KeyError as exc:
            return False, str(exc)
        with supervisor.start_lock(spec):
            return supervisor.stop_channel_process(spec)


#: 进程内共享的渠道服务实例；桌面端与调用方通过 ``services["channels"]`` 取用。
channel_service = ChannelService()


def panel_service(
    spec: ChannelSpec,
    service: ChannelService = channel_service,
) -> Dict[str, Any]:
    """构造单个渠道面板的服务对象.

    Returns:
        ``{"read", "write", "actions", "status"}``，形状与
        ``desktop_bridge`` 的面板路由约定一致：``read()`` 返回当前值，
        ``write(values)`` 落盘后返回最新值，``actions[name]`` 执行按钮动作。
    """

    def read() -> dict:
        snapshot = channel_config.channel_config_snapshot(spec.id)
        status = service.status(spec.id)
        if status is not None:
            snapshot["status"] = status
        return snapshot

    def write(values: Optional[Mapping[str, Any]] = None) -> dict:
        if values:
            channel_config.update_channel_config(spec.id, values)
        return read()

    def action_result(ok: bool, message: str) -> dict:
        return {"ok": ok, "message": message, "values": read()}

    def start() -> dict:
        ok, message = service.start(spec.id)
        return action_result(ok, message)

    def stop() -> dict:
        ok, message = service.stop(spec.id)
        return action_result(ok, message)

    return {
        "read": read,
        "write": write,
        "status": lambda: service.status(spec.id),
        "actions": {
            "save": write,
            "start": start,
            "stop": stop,
        },
    }


def register_services(ctx: Any, service: ChannelService = channel_service) -> None:
    """把渠道服务与每个渠道的面板服务挂到 ``runtime.services``.

    走 ``ctx.service`` 而不是直接写 ``runtime.services``：服务键归本扩展所有，
    卸载时会随其它注册一起删除，不会留下陈旧对象。

    Args:
        ctx: 扩展上下文.
        service: 渠道服务实例；默认是进程内共享的那个.
    """

    ctx.service("channels", service)
    for spec in service.specs:
        ctx.service(f"ui:{spec.id}", panel_service(spec, service))
