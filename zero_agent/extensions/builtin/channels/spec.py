"""渠道声明模型：静态元数据与可编辑配置字段.

这个模块只定义数据形状，不持有任何运行时状态，也不 import 扩展体系之外的
代码。渠道扩展、桌面配置面板、渠道子进程三方共用同一份声明，新增渠道只需
在 :mod:`zero_agent.extensions.builtin.channels.registry` 里加一条记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

__all__ = ["ConfigField", "ChannelSpec"]


@dataclass(frozen=True)
class ConfigField:
    """一个渠道凭据字段的编辑元数据.

    Attributes:
        key: 配置键，同时也是 ``config.yaml`` 中 ``[bots]`` 段的键名.
        label: 展示给用户的字段名.
        kind: 渲染类型，``text`` / ``secret`` / ``list``.
        required: 是否是必填项（缺失时该渠道不可用）.
        env_name: 覆盖用的环境变量名；空表示只能用配置文件.
    """

    key: str
    label: str
    kind: str
    required: bool = False
    env_name: Optional[str] = None


@dataclass(frozen=True)
class ChannelSpec:
    """一个受支持渠道的全部静态元数据.

    Attributes:
        id: 渠道标识，配置键前缀与设置文件名都用它.
        label: 渠道展示名.
        source: 写入任务来源（``TaskContract.source``）的标识.
        module: 渠道子进程入口文件名，例如 ``telegram_app.py``.
        required_keys: 判断「已配置」所必需的键.
        config_fields: 前端可编辑的字段列表，按展示顺序排列.
    """

    id: str
    label: str
    source: str
    module: str
    required_keys: Tuple[str, ...]
    config_fields: Tuple[ConfigField, ...] = ()

    @property
    def required_fields(self) -> Tuple[ConfigField, ...]:
        """返回必填字段子集."""
        return tuple(field for field in self.config_fields if field.required)
