"""扩展点契约：通知、变换、门控三类语义的类型定义.

本模块只定义数据形状与异常，不持有任何运行时状态。
插件作者通常不需要直接 import 这里，运行时会把实例传给回调。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional


class ExtensionVeto(Exception):
    """门控否决一次工具调用.

    门控属于 fail-closed 语义：如果门控回调无法做出判断（例如自身抛异常），
    运行时同样会否决这次调用，而不是放行。
    """

    def __init__(self, reason: str) -> None:
        """构造否决.

        Args:
            reason: 展示给模型和用户的否决原因.
        """
        super().__init__(reason)
        self.reason = reason


@dataclass
class ToolCall:
    """一次工具调用（门控入参，可原地修改 args）.

    Attributes:
        tool_name: 工具名称.
        args: 工具参数；门控回调可以原地修改.
        owner: 该工具在注册表中的归属；内置工具与核心 ``do_*`` 为空字符串.
        definition: 该工具的声明式定义；核心 ``do_*`` 工具或未注册工具为 None.
        response: 触发本次调用的 LLM 响应（可能为 None）；门控据此判定
            「参数为空时会从回复代码块里取代码执行」的工具.
    """

    tool_name: str
    args: Dict[str, Any]
    owner: str = ""
    definition: Any = None
    response: Any = None


@dataclass
class ToolResult:
    """一次工具结果（变换入参）.

    Attributes:
        tool_name: 工具名称.
        args: 工具参数.
        result: handler 返回的原始结果，变换回调可以返回新值.
    """

    tool_name: str
    args: Dict[str, Any]
    result: Any


@dataclass
class LlmRequest:
    """一次模型请求（变换入参）.

    Attributes:
        model: 当前模型名.
        messages: 消息列表；变换回调可以返回新的列表.
        tools: 工具 schema 列表.
        system_prompt: 系统提示词.
        headers: 额外请求头.
    """

    model: str
    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    system_prompt: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)

    def replace(
        self,
        *,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
    ) -> "LlmRequest":
        """返回替换字段后的新请求，保留未提及的字段.

        Args:
            messages: 新消息列表.
            tools: 新工具 schema 列表.
            system_prompt: 新系统提示词.

        Returns:
            新的 LlmRequest 实例.
        """
        return LlmRequest(
            model=self.model,
            messages=self.messages if messages is None else messages,
            tools=self.tools if tools is None else tools,
            system_prompt=(
                self.system_prompt if system_prompt is None else system_prompt
            ),
            headers=dict(self.headers),
        )


@dataclass
class PromptBlock:
    """插件贡献的一段系统提示词.

    Attributes:
        name: 块名称，用于排序、去重与日志.
        text: 块正文.
    """

    name: str
    text: str


@dataclass
class ApprovalRequired:
    """门控要求人类批准这次调用.

    门控回调直接 ``return ctx.confirm(...)``。运行时会暂停任务、向用户提问，
    并用「工具名 + 参数」的指纹把批准绑定到这一次具体操作上。

    ``scope`` 是可选的「批量授权键」：同一任务内、同一 scope 的后续调用在
    通行证有效期内不再重复询问。适合「写同一个文件的不同版本」这类会被模型
    反复改写的场景；不填则严格按单次批准处理。

    Attributes:
        reason: 展示给用户的原因.
        candidates: 可选快捷选项.
        scope: 批量授权键；空串表示只批准单次调用.
    """

    reason: str
    candidates: Optional[List[str]] = None
    scope: str = ""


@dataclass
class ToolCallVerdict:
    """门控的最终判定.

    Attributes:
        action: ``allow`` 放行；``block`` 拒绝；``approve`` 需要人类批准.
        reason: 拒绝或审批的原因，会展示给模型与用户.
        fingerprint: 审批指纹；只有 ``approve`` 时有值.
        scope: 批量授权键；只有 ``approve`` 时可能非空.
        candidates: 门控给出的快捷选项；只有 ``approve`` 时可能非空.
    """

    action: Literal["allow", "block", "approve"]
    reason: str = ""
    fingerprint: str = ""
    scope: str = ""
    candidates: Optional[List[str]] = None

    @property
    def is_allow(self) -> bool:
        """是否放行."""
        return self.action == "allow"

    @property
    def is_block(self) -> bool:
        """是否拒绝."""
        return self.action == "block"

    @property
    def needs_approval(self) -> bool:
        """是否需要人类批准."""
        return self.action == "approve"


@dataclass(frozen=True)
class CommandSpec:
    """插件贡献的一条 slash 命令.

    Attributes:
        name: 命令名（不含前导 ``/``）.
        handler: ``(args: str, agent: ZeroAgent) -> str`` 的可调用对象.
        description: ``/help`` 中的一行说明.
        arg_hint: 参数提示，例如 ``"<backend_name>"``.
        aliases: 备用命令名；不能与内置命令冲突.
        scope: ``frontend`` 供 CLI/TUI/桌面端使用；``channel`` 供 IM 通道使用.
    """

    name: str
    handler: Callable[..., Any]
    description: str = ""
    arg_hint: str = ""
    aliases: tuple[str, ...] = ()
    scope: str = "frontend"


@dataclass(frozen=True)
class UiField:
    """插件声明的一个前端配置字段（与渠道配置字段同构）.

    Attributes:
        key: 配置键.
        label: 展示名.
        type: ``text`` | ``password`` | ``list`` | ``switch`` | ``select``.
        required: 是否必填.
        hint: 帮助文本.
        choices: ``type=select`` 时的可选项.
        secret: 是否按密码字段渲染（不回显原值）.
    """

    key: str
    label: str
    type: str = "text"
    required: bool = False
    hint: str = ""
    choices: tuple[str, ...] = ()
    secret: bool = False


@dataclass(frozen=True)
class UiAction:
    """插件声明的一个前端操作按钮.

    Attributes:
        id: 操作标识，交给扩展自己的 handler 分派.
        label: 按钮文字.
        confirm: 非空时点击前二次确认的文案.
    """

    id: str
    label: str
    confirm: str = ""


@dataclass(frozen=True)
class UiPanel:
    """插件声明的一个前端设置面板.

    前端只做一次通用渲染：字段与操作全部来自面板声明，新增插件不需要改前端。

    Attributes:
        id: 面板标识，也是读写 handler 的服务键（``ui:<id>``）.
        label: 面板标题.
        description: 面板说明.
        fields: 可编辑字段.
        actions: 可触发的操作.
        mount: 挂载位置，例如 ``settings`` 或 ``channels``.
        order: 同 mount 内的排序权重，越小越靠前.
    """

    id: str
    label: str
    description: str = ""
    fields: tuple[UiField, ...] = ()
    actions: tuple[UiAction, ...] = ()
    mount: str = "settings"
    order: int = 100
