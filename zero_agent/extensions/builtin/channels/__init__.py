"""渠道扩展：把 IM 渠道做成自包含的内置扩展.

这个包对外只有 :func:`setup` 一个入口。它**只注册、不启动**：加载扩展不会
拉起任何 bot 子进程，否则 CLI 跑一次普通任务就会顺带起七个渠道（见验证门槛
V6）。真正的启动由用户在前端点「启动」或显式调用 service 触发。

自包含约束：本包内除本包自身模块外，只允许 import 标准库、
``zero_agent.extensions.*``、``zero_agent.utils.*``、``zero_agent.core.policy.*``。
桌面端、runner、配置系统都通过 :mod:`registry` / :mod:`spec` 读取声明，
而不是反过来被本包依赖。

注册两类贡献点：

* ``ui_panel``：每个渠道一个设置面板，字段与按钮全部来自 ``registry``；
* ``runtime.services``：``channels`` 与 ``ui:<id>``，供前端路由按约定调用。
"""

from __future__ import annotations

from typing import Any

__all__ = ["setup"]


def setup(ctx: Any) -> None:
    """注册渠道扩展的全部贡献点.

    Args:
        ctx: 扩展上下文，由运行时构造.
    """

    from zero_agent.extensions.builtin.channels.panels import channel_panels
    from zero_agent.extensions.builtin.channels.service import register_services

    # 配置面板：前端只做通用渲染，字段与操作都来自这里。
    for panel in channel_panels():
        ctx.ui_panel(
            id=panel.id,
            label=panel.label,
            description=panel.description,
            fields=panel.fields,
            actions=panel.actions,
            mount=panel.mount,
            order=panel.order,
        )

    # 面板的读写与启停通过 services 分派；此处只挂对象，不触发任何进程。
    register_services(ctx.runtime)
