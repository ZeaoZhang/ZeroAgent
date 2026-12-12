"""插件运行时：发现、加载、事件分发与注册归属.

这是扩展体系的唯一入口。调用方（``ZeroAgent`` / ``BaseHandler`` / ``AgentLoop``）
只通过 :class:`ExtensionRuntime` 暴露的几个方法接入扩展能力，
不直接接触插件模块。

设计要点（见 ``docs/extension-design.md`` 第六节）:

- 目录即插件，可选 JSON 兼容性声明；只扫描一层。
- 三类扩展点语义：通知、变换、门控。门控 fail-closed。
- 注册有归属，可整体撤销；registry 重建后能重放。
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import logging
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from zero_agent.core.config import normalize_permission_mode
from zero_agent.extensions.context import ExtensionContext
from zero_agent.extensions.events import (
    ApprovalRequired,
    CommandSpec,
    ExtensionVeto,
    LlmRequest,
    PromptBlock,
    ToolCall,
    ToolCallVerdict,
    ToolResult,
    UiPanel,
)
from zero_agent.tools.registry import ToolDefinition, ToolRegistry

_logger = logging.getLogger("zero_agent.extensions")

# 插件导入 / 卸载共享进程级 ``sys.modules``；桌面多会话必须串行化，
# 否则一个会话卸载插件时另一个会话可能正在导入同名模块。
_IMPORT_LOCK = threading.RLock()

DEFAULT_EXTENSION_HOME = "~/.zeroagent"

# 通知型事件的唯一合法集合。核心循环只允许触发这些事件；
# 变换与门控各有独立入口，不能混用。
NOTIFY_EVENTS = frozenset({
    "agent_start",
    "turn_start",
    "llm_before",
    "llm_after",
    "tool_before",
    "tool_after",
    "turn_end",
    "agent_end",
})

# dispatch 注入的内部参数键，不参与审批指纹
_INTERNAL_ARG_KEYS = frozenset({"_index", "_tool_num"})

# 通知负载里按引用传递的键：这些是运行期对象，深拷贝既昂贵（provider 响应
# 可能带整段 raw payload）又容易语义走样。其余键（messages / args / tools 等
# 容器）一律深拷贝，因此回调原地修改不会污染真实请求或历史。
_REFERENCE_PAYLOAD_KEYS = frozenset({
    "handler",
    "response",
    "outcome",
    "terminal",
    "client",
})

NotifyCallback = Callable[[Dict[str, Any]], None]
GateCallback = Callable[[ToolCall], Any]
TransformCallback = Callable[[Any], Any]
PromptFactory = Callable[[], str]

# 单个提示词块的字符上限；超限截断并告警（设计第十四节的风险缓解）
_MAX_PROMPT_BLOCK_CHARS = 16_000


def _default_home() -> Path:
    """返回默认扩展根目录."""
    return Path(DEFAULT_EXTENSION_HOME).expanduser()


def approval_fingerprint(tool_name: str, args: Dict[str, Any]) -> str:
    """计算一次调用的审批指纹.

    指纹绑定工具名与全部业务参数（忽略 ``_index`` 等内部键），因此模型只要
    改了目标或内容，就需要重新请求批准。

    Args:
        tool_name: 工具名.
        args: 工具参数.

    Returns:
        短哈希指纹.
    """
    payload = {
        key: value
        for key, value in (args or {}).items()
        if key not in _INTERNAL_ARG_KEYS
    }
    blob = json.dumps(
        {"tool": tool_name, "args": payload},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def discover(home: Optional[Path | str] = None) -> List[Tuple[str, Path, bool]]:
    """发现扩展目录下的插件.

    只扫描一层，不递归。规则:

    - ``*.py``（不以 ``_`` 或 ``.`` 开头）为单文件插件.
    - 含 ``__init__.py`` 的子目录为目录插件.
    - ``_`` 开头、``.`` 开头与 ``__pycache__`` 一律跳过.

    Args:
        home: 扩展根目录，默认 ``~/.zeroagent``.

    Returns:
        ``(插件名, 入口路径, 是否目录插件)`` 列表，按名称排序.
    """
    root = Path(home).expanduser() if home is not None else _default_home()
    extensions_dir = root / "extensions"
    if not extensions_dir.is_dir():
        return []

    found: List[Tuple[str, Path, bool]] = []
    for entry in sorted(extensions_dir.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(("_", ".")):
            continue
        # Candidate releases live outside extensions/ by default; if a custom
        # layout nests them here, never treat staged code as a loadable plugin.
        if entry.name == "candidate_releases":
            continue
        if entry.is_file() and entry.suffix == ".py":
            found.append((entry.stem, entry, False))
        elif entry.is_dir():
            init_file = entry / "__init__.py"
            if init_file.is_file():
                found.append((entry.name, init_file, True))
    return found


def _plugin_module_name(name: str) -> str:
    """Return the synthetic module name used for one plugin."""

    return "zero_extension_" + re.sub(r"\W", "_", name)


def _import_plugin(name: str, path: Path, is_package: bool) -> Any:
    """按文件路径导入一个插件模块.

    Args:
        name: 插件名.
        path: 入口文件路径.
        is_package: 是否为目录插件（需要包语义以支持相对导入）.

    Returns:
        已执行的模块对象.

    Raises:
        ImportError: 模块无法构造或执行失败.
    """
    module_name = _plugin_module_name(name)
    # SourceFileLoader 的 pyc 校验精度是秒级 mtime + size；同一秒内改写
    # 且长度不变的插件会被误判为未变，热重载读到旧代码。导入前清掉缓存。
    if is_package:
        for cache_dir in path.parent.rglob("__pycache__"):
            shutil.rmtree(cache_dir, ignore_errors=True)
    else:
        cache_dir = path.parent / "__pycache__"
        for pyc in cache_dir.glob(f"{path.stem}.*.py[co]"):
            try:
                pyc.unlink()
            except OSError:
                pass
    if is_package:
        spec = importlib.util.spec_from_file_location(
            module_name,
            path,
            submodule_search_locations=[str(path.parent)],
        )
    else:
        spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为扩展 {name} 构造模块规格")
    module = importlib.util.module_from_spec(spec)
    with _IMPORT_LOCK:
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return module


class ExtensionRuntime:
    """插件运行时.

    Attributes:
        registry: 当前使用的工具注册表.
        home: 扩展根目录.
        agent: 所属 ZeroAgent；内置扩展可借此访问 config/handler.
        services: 供内置扩展使用的依赖注入表（如 langfuse tracer）.
    """

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        home: Optional[Path | str] = None,
        config: Any = None,
        agent: Any = None,
    ) -> None:
        """初始化运行时（不加载任何插件）.

        Args:
            registry: 已包含内置工具的工具注册表.
            home: 扩展根目录，默认 ``~/.zeroagent``.
            config: 可选的 AgentConfig，传给插件上下文.
            agent: 所属 ZeroAgent；内置扩展用它访问 handler/config.
        """
        self.registry = registry
        self.home = Path(home).expanduser() if home is not None else _default_home()
        self.config = config
        self.agent = agent
        self.services: Dict[str, Any] = {}

        self._loaded: Dict[str, Any] = {}
        self._signatures: Dict[str, str] = {}
        self._teardowns: Dict[str, Callable[[], None]] = {}
        self._notify: Dict[str, List[Tuple[str, NotifyCallback]]] = {}
        self._tool_call: List[Tuple[str, GateCallback]] = []
        self._tool_result: List[Tuple[str, TransformCallback]] = []
        self._llm_request: List[Tuple[str, TransformCallback]] = []
        self._prompt_blocks: List[Tuple[str, str, PromptFactory]] = []
        self._tool_defs: List[Tuple[str, ToolDefinition]] = []
        # 扩展贡献的 slash 命令与前端面板；与 _tool_defs 一样按 owner 归属，
        # 走 _purge_owner 统一撤销。
        self._commands: List[Tuple[str, CommandSpec]] = []
        self._ui_panels: List[Tuple[str, UiPanel]] = []
        # services 的键也按 owner 归属；卸载插件时随之删除，避免残留指向
        # 已卸载扩展的陈旧对象。
        self._service_owners: Dict[str, str] = {}
        # 内置扩展（permission_gate 等）的归属；它们不经 load_all 加载，
        # 单独记录才能在 release() 时一并撤销
        self._builtin_owners: List[str] = []
        # 已安装内置扩展的模块对象；重载失败时用它回滚旧注册
        self._builtin_modules: Dict[str, Any] = {}
        self._approvals: Dict[str, Tuple[float, str]] = {}
        # 批量授权：键为 (task_id, scope)，值为过期时间。
        # 用于「同一任务内反复写同一个文件」时不重复弹审批。
        self._scope_grants: Dict[Tuple[str, str], float] = {}

    # ---- 加载与卸载 -----------------------------------------------------

    def load_all(self) -> int:
        """加载全部可发现的插件.

        单次加载 = 一次 :meth:`sync_plugins` 同步；重复调用不会重复执行
        ``setup``，因此不会重复登记 prompt block 或通知订阅。

        Returns:
            本次新加载的插件数量.
        """
        report = self.sync_plugins(force=False)
        return len(report["loaded"])

    def sync_plugins(self, force: bool = False) -> Dict[str, Any]:
        """把已加载插件同步到磁盘现状（新增 / 变化 / 删除）.

        签名在尝试加载**之前**记录（``unload_owner`` 会清掉签名，因此放在
        卸载之后）：同一份坏代码只尝试一次，文件改动或 ``force=True``（手动
        ``/update workflow``）才会重试。

        Args:
            force: True 时无条件重载所有已发现插件（手动 ``/update workflow``）.

        Returns:
            ``{"loaded": [...], "reloaded": [...], "removed": [...], "failed": {...}}``.
        """
        report: Dict[str, Any] = {
            "loaded": [],
            "reloaded": [],
            "removed": [],
            "failed": {},
        }
        try:
            discovered = {
                name: (path, is_package)
                for name, path, is_package in discover(self.home)
            }
        except Exception as exc:  # noqa: BLE001 - 目录不可读不得阻断启动
            _logger.warning("扩展目录扫描失败，已跳过: %s", exc)
            report["failed"]["<discover>"] = str(exc)
            return report

        for name in list(self._loaded):
            if name in discovered:
                continue
            if self.unload_owner(name):
                report["removed"].append(name)

        for name in sorted(discovered):
            path, is_package = discovered[name]
            loaded = name in self._loaded
            signature = self._plugin_signature(path, is_package)
            # Activation boundary: a staged plugin whose bytes were copied into
            # extensions/ without a verified release must not load, even in
            # permission_mode=full (this path has no tool gate).
            from zero_agent.release.guard import unverified_plugin_error

            guard_error = unverified_plugin_error(path, home=self.home)
            if guard_error:
                if loaded and not self.unload_owner(name):
                    loaded = False
                self._signatures[name] = signature
                report["failed"][name] = guard_error
                _logger.warning(
                    "%s %s 被候选发布守卫阻止: %s",
                    "重载" if loaded else "加载", name, guard_error,
                )
                continue
            # Check even when the Python signature is unchanged: a manifest
            # edit can both revoke compatibility and restore it without force.
            from zero_agent.extensions.skill_manager import plugin_compatibility_error

            error = plugin_compatibility_error(path, is_package)
            if error:
                if loaded:
                    self.unload_owner(name)
                self._signatures.pop(name, None)
                report["failed"][name] = error
                _logger.warning("插件 %s 不兼容，已跳过: %s", name, error)
                continue
            if not force and self._signatures.get(name) == signature:
                continue
            if loaded and not self.unload_owner(name):
                loaded = False
            # 失败也记录签名：坏插件不会每轮重试（unload_owner 会清签名，
            # 所以必须放在卸载之后）。
            self._signatures[name] = signature
            try:
                with _IMPORT_LOCK:
                    self._load_one(name, path, is_package)
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - 插件失败不得阻断启动
                report["failed"][name] = str(exc)
                _logger.warning("%s %s 失败，已跳过: %s",
                                "重载" if loaded else "加载", name, exc)
                continue
            report["reloaded" if loaded else "loaded"].append(name)
        return report

    def _plugin_signature(self, path: Path, is_package: bool) -> str:
        """Return a content signature for one plugin entry.

        Directory plugins hash every ``*.py`` below the entry (excluding
        ``__pycache__``); single-file plugins hash only the entry file.
        Absolute paths are included so switching ``extensions.home`` cannot
        make a same-named plugin look unchanged.

        Args:
            path: 插件入口路径.
            is_package: 是否目录插件.

        Returns:
            sha256 十六进制摘要.
        """
        # 目录插件的入口是 ``<pkg>/__init__.py``，必须从包目录起递归，
        # 否则 rglob 作用在单个文件上返回空集，签名恒等于空摘要，
        # 目录插件的任何修改都不会被判定为「已变化」。
        entry = path.parent if is_package else path
        files = sorted(entry.rglob("*.py")) if is_package else [path]
        rows: List[str] = []
        for item in files:
            if "__pycache__" in item.parts:
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            rows.append(
                f"{item.resolve()}|{stat.st_mtime_ns}|{stat.st_size}"
            )
        return hashlib.sha256("\n".join(sorted(rows)).encode("utf-8")).hexdigest()

    def set_home(self, home: Optional[Path | str]) -> None:
        """Point the runtime at a new extension home without reloading."""

        self.home = Path(home).expanduser() if home is not None else _default_home()

    @property
    def installed_builtins(self) -> List[str]:
        """Return a copy of the installed builtin-extension owner names."""

        return list(self._builtin_owners)

    def _clear_plugin_modules(self, name: str) -> None:
        """Drop one plugin's synthetic modules (package children included)."""

        prefix = _plugin_module_name(name)
        for key in list(sys.modules):
            if key == prefix or key.startswith(prefix + "."):
                sys.modules.pop(key, None)

    def unload_owner(self, owner: str) -> bool:
        """Execute teardown and revoke every registration owned by *owner*.

        Args:
            owner: 插件或内置扩展名.

        Returns:
            True 表示该归属此前存在（已加载、已登记或已注册）.
        """
        with _IMPORT_LOCK:
            existed = owner in self._loaded or owner in self._teardowns
            teardown = self._teardowns.pop(owner, None)
            if teardown is not None:
                try:
                    teardown()
                except Exception as exc:  # noqa: BLE001 - 清理失败不影响卸载
                    _logger.warning("扩展 %s 的清理回调失败: %s", owner, exc)
            self._purge_owner(owner)
            existed = existed or owner in self._builtin_owners
            self._loaded.pop(owner, None)
            self._signatures.pop(owner, None)
            self._builtin_modules.pop(owner, None)
            if owner in self._builtin_owners:
                self._builtin_owners.remove(owner)
            self._clear_plugin_modules(owner)
            return existed

    def unload_all_plugins(self) -> None:
        """Unload every external plugin, keeping builtin extensions loaded."""

        for name in list(self._loaded):
            self.unload_owner(name)

    def register_builtin_module(self, name: str, module: Any) -> None:
        """Record one builtin extension's module object for later rollback.

        Args:
            name: 内置扩展归属名.
            module: 已成功执行 ``setup`` 的模块对象.
        """
        self._builtin_modules[name] = module

    @staticmethod
    def load_builtin_module(module_path: str, *, reexecute: bool = True) -> Any:
        """Load *module_path*, optionally re-executing an imported module.

        两点原因让它不等于 ``importlib.import_module``：

        1. 已导入的模块由 ``sys.modules`` 直接返回，``import_module`` 永远
           拿不到文件改动——内置扩展的代码热重载必须走 ``importlib.reload``。
        2. SourceFileLoader 的 pyc 校验是秒级 mtime + size；同一秒内改写且
           长度不变的文件会命中旧字节码，因此重载前先删掉该模块的 pyc
           （与 :func:`_import_plugin` 同一理由）。

        ``reexecute=False`` 用于进程内的**首次**安装：此时 ``sys.modules`` 里的
        对象就是刚导入的代码，再执行一遍纯属浪费，还会丢掉测试对模块属性的替换。

        Args:
            module_path: 可导入的模块路径（如 ``zero_agent.extensions...``）.
            reexecute: 已导入时是否重新执行模块代码.

        Returns:
            已执行的模块对象.

        Raises:
            ImportError: 模块无法导入或 ``reload`` 执行失败.
        """
        # Another channel thread can see a module in sys.modules before its
        # body has finished. Join Python's import lock even on a cache hit.
        reload_existing = reexecute and module_path in sys.modules
        module = importlib.import_module(module_path)
        if not reload_existing:
            return module
        filename = getattr(module, "__file__", None)
        if filename:
            source = Path(filename)
            for pyc in (source.parent / "__pycache__").glob(f"{source.stem}.*.py[co]"):
                try:
                    pyc.unlink()
                except OSError:
                    pass
        return importlib.reload(module)

    def reload_builtin(self, name: str, module_path: str) -> bool:
        """Re-run one builtin extension's ``setup`` after unloading it.

        导入在卸载之前完成（导入失败不破坏现有注册）；``setup`` 失败时用旧
        模块重新安装一次，保证安全类扩展不会因为一次失败的重载而彻底消失。

        模块走 :meth:`load_builtin_module`，因此内置扩展的源码改动会被重新
        执行。已知边界：``importlib.reload`` 复用同一个模块对象，回滚分支里的
        ``previous.setup(...)`` 执行的是重载后的代码；``setup`` 失败通常由它
        读到的数据（如坏的 ``mcp.json``）导致，回滚效果与改动前一致。

        Args:
            name: 内置扩展归属名.
            module_path: 可导入的模块路径.

        Returns:
            True 表示重装成功.

        Raises:
            Exception: 模块导入或 setup 失败（已撤销半成品注册并尽力回滚）.
        """
        with _IMPORT_LOCK:
            module = self.load_builtin_module(module_path)
            previous = self._builtin_modules.get(name)
            self.unload_owner(name)
            try:
                teardown = module.setup(ExtensionContext(name, self))
                if callable(teardown):
                    self.register_teardown(name, teardown)
                self.track_owner(name)
                self._builtin_modules[name] = module
            except (Exception, SystemExit):
                self.unregister_owner(name)
                if previous is not None:
                    try:
                        previous.setup(ExtensionContext(name, self))
                        self.track_owner(name)
                        self._builtin_modules[name] = previous
                        _logger.warning(
                            "内置扩展 %s 重载失败，已回滚到旧注册", name,
                        )
                    except Exception as exc:  # noqa: BLE001 - 回滚失败只能记录
                        self.unregister_owner(name)
                        self._builtin_modules.pop(name, None)
                        _logger.error(
                            "内置扩展 %s 重载失败且回滚失败，该扩展当前未生效: %s",
                            name,
                            exc,
                        )
                raise
            return True

    def _load_one(self, name: str, path: Path, is_package: bool) -> None:
        """加载单个插件并调用其 setup.

        setup 中途失败时必须撤销它已经产生的全部注册，否则会留下无法卸载的
        工具或门控（门控还可能 fail-closed 拒绝一切调用）。

        Args:
            name: 插件名.
            path: 入口文件.
            is_package: 是否目录插件.

        Raises:
            Exception: 模块导入或 setup 抛出的任何异常，由调用方记录跳过.
        """
        context = ExtensionContext(name, self)
        try:
            module = _import_plugin(name, path, is_package)
            setup = getattr(module, "setup", None)
            if not callable(setup):
                raise TypeError(f"扩展 {name} 缺少 setup(ctx) 入口")
            teardown = setup(context)
            if callable(teardown):
                self._teardowns[name] = teardown
        except (Exception, SystemExit):
            self._purge_owner(name)
            self._clear_plugin_modules(name)
            raise
        self._loaded[name] = module

    def _purge_owner(self, owner: str) -> None:
        """彻底清除某个归属留下的全部注册（用于加载失败与卸载）.

        Args:
            owner: 归属名.
        """
        self.registry.release_owner(owner)
        self._tool_defs = [
            item for item in self._tool_defs if item[0] != owner
        ]
        self._tool_call = [
            item for item in self._tool_call if item[0] != owner
        ]
        self._tool_result = [
            item for item in self._tool_result if item[0] != owner
        ]
        self._llm_request = [
            item for item in self._llm_request if item[0] != owner
        ]
        self._prompt_blocks = [
            item for item in self._prompt_blocks if item[0] != owner
        ]
        self._commands = [
            item for item in self._commands if item[0] != owner
        ]
        self._ui_panels = [
            item for item in self._ui_panels if item[0] != owner
        ]
        for key in [key for key, key_owner in self._service_owners.items() if key_owner == owner]:
            self.services.pop(key, None)
            self._service_owners.pop(key, None)
        for event in list(self._notify):
            self._notify[event] = [
                item for item in self._notify[event] if item[0] != owner
            ]
            if not self._notify[event]:
                del self._notify[event]

    def register_teardown(self, owner: str, callback: Callable[[], None]) -> None:
        """登记一个卸载回调（内置扩展用；插件可通过 setup 返回值登记）.

        Args:
            owner: 归属名.
            callback: 卸载时调用的无参函数.
        """
        self._teardowns[owner] = callback

    def track_owner(self, owner: str) -> None:
        """登记一个内置扩展的注册归属，使其注册能被 :meth:`release` 撤销.

        内置扩展不像外部插件那样经过 ``_load_one``，不会进入 ``_loaded``，
        因此必须单独登记，否则 ``release()`` 后它们的工具与回调会残留。

        Args:
            owner: 归属名（例如 ``permission_gate``）.
        """
        if owner not in self._builtin_owners:
            self._builtin_owners.append(owner)

    def unregister_owner(self, owner: str) -> None:
        """撤销某个归属的全部注册（内置扩展安装失败时清理半成品）.

        Args:
            owner: 归属名.
        """
        self._purge_owner(owner)
        if owner in self._builtin_owners:
            self._builtin_owners.remove(owner)

    def release(self) -> None:
        """卸载全部插件与内置扩展，撤销注册并执行清理回调."""
        owners = list(dict.fromkeys([
            *self._teardowns,
            *self._loaded,
            *self._builtin_owners,
        ]))
        for owner in owners:
            try:
                self.unload_owner(owner)
            except Exception as exc:  # noqa: BLE001 - 清理失败不影响卸载
                _logger.warning("扩展 %s 卸载失败: %s", owner, exc)
        self._teardowns.clear()
        self._loaded.clear()
        self._signatures.clear()
        self._builtin_owners.clear()
        self._builtin_modules.clear()
        self._notify.clear()
        self._tool_call.clear()
        self._tool_result.clear()
        self._llm_request.clear()
        self._prompt_blocks.clear()
        self._tool_defs.clear()
        self._commands.clear()
        self._ui_panels.clear()
        self._approvals.clear()
        self._scope_grants.clear()
        self._service_owners.clear()
        self.services.clear()
        self.agent = None

    def attach_registry(self, registry: ToolRegistry) -> None:
        """在 registry 被重建后重放全部插件工具注册.

        ``AgentConfig`` 热重载可能在语言变化时重建 registry，若不重放，
        插件工具会随旧 registry 一起消失。

        Args:
            registry: 新的工具注册表.
        """
        self.registry = registry
        for owner, definition in self._tool_defs:
            registry.register(definition, owner=owner)

    # ---- 注册回调 -------------------------------------------------------

    def register_tool(self, owner: str, definition: ToolDefinition) -> None:
        """注册插件工具，并记录冲突与归属.

        Args:
            owner: 插件名.
            definition: 工具定义.
        """
        existing_owner = self.registry.owner_of(definition.name)
        if self.registry.get(definition.name) is not None and existing_owner != owner:
            _logger.warning(
                "扩展 %s 覆盖工具 %s（原归属: %s）",
                owner,
                definition.name,
                existing_owner or "builtin",
            )
        # 避免同一插件重复加载时重复记录
        self._tool_defs = [
            (item_owner, item_def)
            for item_owner, item_def in self._tool_defs
            if not (item_owner == owner and item_def.name == definition.name)
        ]
        self._tool_defs.append((owner, definition))
        self.registry.register(definition, owner=owner)

    def subscribe_notify(
        self,
        event: str,
        owner: str,
        callback: NotifyCallback,
    ) -> None:
        """订阅通知型事件."""
        if event not in NOTIFY_EVENTS:
            _logger.warning("忽略未知的扩展通知订阅: %s", event)
            return
        self._notify.setdefault(event, []).append((owner, callback))

    def subscribe_tool_call(self, owner: str, callback: GateCallback) -> None:
        """订阅门控型事件."""
        self._tool_call.append((owner, callback))

    def subscribe_tool_result(self, owner: str, callback: TransformCallback) -> None:
        """订阅工具结果变换."""
        self._tool_result.append((owner, callback))

    def subscribe_llm_request(self, owner: str, callback: TransformCallback) -> None:
        """订阅模型请求变换."""
        self._llm_request.append((owner, callback))

    def subscribe_prompt_block(
        self,
        owner: str,
        name: str,
        factory: PromptFactory,
    ) -> None:
        """订阅提示词块."""
        self._prompt_blocks.append((owner, name, factory))

    # ---- 命令与界面贡献 -------------------------------------------------

    def register_service(self, owner: str, key: str, value: Any) -> None:
        """登记一个由扩展提供的进程内服务对象.

        与工具、命令一样按 owner 归属；``unload_owner`` / ``release`` 会删除
        对应键，避免卸载后前端仍拿到旧扩展的对象。

        Args:
            owner: 插件名.
            key: ``services`` 键（例如 ``channels`` 或 ``ui:wechat``）.
            value: 服务对象，语义由扩展与前端约定.
        """
        self.services[key] = value
        self._service_owners[key] = owner

    def register_command(self, owner: str, spec: CommandSpec) -> None:
        """登记一条插件 slash 命令.

        同名命令以最后一次注册为准（同一插件重跑 ``setup`` 不会留下重复项）；
        与内置命令的冲突由前端索引裁决，内置命令优先。

        Args:
            owner: 插件名.
            spec: 命令声明.
        """
        if spec.scope not in {"frontend", "channel"}:
            _logger.warning(
                "扩展 %s 的命令 /%s 声明了未知 scope=%r，已忽略",
                owner,
                spec.name,
                spec.scope,
            )
            return
        self._commands = [
            (item_owner, item_spec)
            for item_owner, item_spec in self._commands
            if not (item_owner == owner and item_spec.name == spec.name)
        ]
        self._commands.append((owner, spec))

    def iter_commands(self, scope: Optional[str] = None) -> List[CommandSpec]:
        """返回已注册的插件命令.

        Args:
            scope: 给定时只返回该作用域的命令（``frontend`` / ``channel``）；
                None 返回全部.

        Returns:
            命令声明列表；每个插件同名命令只保留最新一条.
        """
        return [
            spec
            for _owner, spec in self._commands
            if scope is None or spec.scope == scope
        ]

    def register_ui_panel(self, owner: str, panel: UiPanel) -> None:
        """登记一个插件前端面板（同 owner + id 覆盖旧声明）.

        Args:
            owner: 插件名.
            panel: 面板声明.
        """
        self._ui_panels = [
            (item_owner, item_panel)
            for item_owner, item_panel in self._ui_panels
            if not (item_owner == owner and item_panel.id == panel.id)
        ]
        self._ui_panels.append((owner, panel))

    def ui_panels(self, mount: Optional[str] = None) -> List[UiPanel]:
        """返回已注册的前端面板，按 ``order`` 排序.

        Args:
            mount: 给定时只返回挂载在该位置的面板.

        Returns:
            面板声明列表.
        """
        panels = [
            panel
            for _owner, panel in self._ui_panels
            if mount is None or panel.mount == mount
        ]
        return sorted(panels, key=lambda panel: (panel.order, panel.id))

    # ---- 事件分发 -------------------------------------------------------

    @property
    def permission_mode(self) -> str:
        """Return the effective tool-gating mode (``ask`` or ``full``).

        缺省按 ``ask`` 处理：*没有* config 的运行时（单元测试、外部装配）
        不应该因为少传一个参数而静默进入免审批模式。
        """

        return normalize_permission_mode(
            getattr(self.config, "permission_mode", None),
            default="ask",
        )

    @property
    def has_llm_request_subscribers(self) -> bool:
        """是否有插件订阅模型请求变换.

        核心循环据此决定是否深拷贝 messages/tools：没有订阅者时不做任何
        额外复制，避免为不使用该扩展点的用户增加每轮开销。
        """
        return bool(self._llm_request)

    def notify(self, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        """分发通知型事件；单个回调失败不影响其他回调.

        每个回调收到的是负载的浅拷贝，避免一个回调的修改污染后续回调。

        Args:
            event: 事件名.
            payload: 事件负载.
        """
        if event not in NOTIFY_EVENTS:
            _logger.warning("忽略未知的扩展通知事件: %s", event)
            return
        data = payload if isinstance(payload, dict) else {}
        for owner, callback in self._notify.get(event, []):
            try:
                callback(self._isolate_payload(data))
            except Exception as exc:  # noqa: BLE001 - 通知失败只记录
                _logger.warning("扩展 %s 的 %s 回调失败: %s", owner, event, exc)

    @staticmethod
    def _isolate_payload(data: Dict[str, Any]) -> Dict[str, Any]:
        """为单个通知回调生成隔离副本.

        通知型事件是「只观察」契约：回调拿到的是负载的深拷贝，因此原地修改
        ``messages`` / ``args`` 之类嵌套结构不会污染真实请求或历史。少数键
        （``handler`` / ``response`` / ``outcome`` / ``terminal`` / ``client``）
        是运行期对象，深拷贝既昂贵又容易语义走样，按引用传递并标明只读。

        Args:
            data: 原始负载.

        Returns:
            供回调使用的副本.
        """
        isolated: Dict[str, Any] = {}
        for key, value in data.items():
            if key in _REFERENCE_PAYLOAD_KEYS:
                isolated[key] = value
                continue
            try:
                isolated[key] = copy.deepcopy(value)
            except Exception:  # noqa: BLE001 - 深拷贝失败时退回引用
                isolated[key] = value
        return isolated

    def evaluate_tool_call(
        self,
        tool_name: str,
        args: Dict[str, Any],
        task_id: str = "",
        response: Any = None,
    ) -> ToolCallVerdict:
        """执行工具调用门控，返回三态判定.

        门控回调可以直接修改 ``args``（原地），返回 ``ctx.block(...)`` 拒绝，
        返回 ``ctx.confirm(...)`` 要求人类批准。**fail-closed**：门控自身异常
        时返回拒绝，而不是放行。

        模式语义：``full`` 直接返回 ``allow``，**不构造** :class:`ToolCall`、
        **不执行任何** ``on_tool_call`` 回调，因此插件的 ``block`` / veto /
        门控异常同样不生效；``ask`` 才执行下一段描述的审批三态与 fail-closed。

        审批指纹绑定「工具名 + 参数」，并用后即焚：批准只对完全相同的一次
        调用有效。

        Args:
            tool_name: 工具名.
            args: 工具参数，可被回调原地修改.
            task_id: 当前任务标识，用于限定审批通行证的作用域.
            response: 触发本次调用的 LLM 响应；门控用它判定「参数为空时会
                执行回复代码块」的工具.

        Returns:
            ToolCallVerdict.
        """
        if self.permission_mode == "full":
            return ToolCallVerdict("allow")
        if not self._tool_call:
            return ToolCallVerdict("allow")

        call = ToolCall(
            tool_name=tool_name,
            args=args,
            owner=self.registry.owner_of(tool_name) or "",
            definition=self.registry.get(tool_name),
            response=response,
        )
        approval_reason = ""
        approval_fingerprint_value = ""
        approval_scope_value = ""
        approval_candidates: Optional[List[str]] = None
        for owner, callback in self._tool_call:
            try:
                result = callback(call)
            except ExtensionVeto as veto:
                return ToolCallVerdict("block", veto.reason)
            except Exception as exc:  # noqa: BLE001 - 门控必须 fail-closed
                _logger.warning("门控 %s 执行失败，按 fail-closed 拒绝: %s", owner, exc)
                return ToolCallVerdict(
                    "block", f"门控 {owner} 执行失败，本次调用已被拒绝",
                )
            if isinstance(result, ApprovalRequired):
                # 先记下审批需求，跑完全部门控再决定，避免通行证被后续 block 白烧
                if not approval_fingerprint_value:
                    approval_fingerprint_value = approval_fingerprint(tool_name, args)
                    approval_reason = result.reason
                    approval_scope_value = result.scope or ""
                    approval_candidates = list(result.candidates or ()) or None
                continue
            if isinstance(result, ExtensionVeto):
                return ToolCallVerdict("block", result.reason)
            if result is False:
                return ToolCallVerdict("block", f"被扩展 {owner} 拒绝")
            if result is not None:
                # fail-closed：门控只认 None（放行）、block / confirm / False。
                # 其它返回值说明插件作者意图不明确，按“判断不了就阻止”处理，
                # 避免拼错返回值导致门控静默失效。
                _logger.warning(
                    "门控 %s 返回了无法识别的判定 %r，按 fail-closed 拒绝",
                    owner,
                    result,
                )
                return ToolCallVerdict(
                    "block",
                    f"门控 {owner} 返回了无法识别的判定，本次调用已被拒绝",
                )

        if approval_fingerprint_value:
            if self.consume_approval(
                approval_fingerprint_value,
                task_id=task_id,
                scope=approval_scope_value,
            ):
                return ToolCallVerdict("allow")
            return ToolCallVerdict(
                "approve",
                approval_reason,
                approval_fingerprint_value,
                approval_scope_value,
                approval_candidates,
            )
        return ToolCallVerdict("allow")

    # ---- 审批通行证 -----------------------------------------------------

    def grant_approval(
        self,
        fingerprint: str,
        ttl: float = 600.0,
        task_id: str = "",
        scope: str = "",
    ) -> None:
        """为一次具体调用发放一次性通行证，并可选登记批量授权.

        通行证绑定任务：只有同一 task_id 的调用才能消费它，避免批准在任务结束
        后被后续任务复用。

        ``scope`` 非空时额外登记一个批量授权：同一任务内、同一 scope 的后续
        调用在有效期内不再重复询问。用于「模型把同一个文件反复改写」的审批
        疲劳场景（例如内容只差一个换行）。批量授权按 ``scope`` 生效，与指纹
        无关，因此内容变化也会被放行——这是刻意的取舍，靠 TTL + 任务绑定 +
        路径级 scope 把窗口限制到最小。

        Args:
            fingerprint: 由 :func:`approval_fingerprint` 计算.
            ttl: 通行证有效期（秒）.
            task_id: 任务标识；必须与消费时完全一致才生效（空串只匹配空串，
                不表示「任意任务」）.
            scope: 批量授权键（例如「工具名 + 目标绝对路径」）；空串表示不登记.
        """
        if not fingerprint:
            return
        expiry = time.monotonic() + ttl
        self._approvals[fingerprint] = (expiry, task_id)
        if scope:
            self._scope_grants[(task_id, scope)] = expiry

    def consume_approval(
        self,
        fingerprint: str,
        task_id: str = "",
        scope: str = "",
    ) -> bool:
        """消费通行证；无论成功与否都会清除该指纹对应的一次性通行证.

        Args:
            fingerprint: 审批指纹.
            task_id: 当前任务标识；必须与发放时完全一致，空串不匹配任何
                带任务名的通行证.
            scope: 批量授权键；一次性通行证不可用时按它命中残留授权.

        Returns:
            True 表示这次调用已被批准.
        """
        if not fingerprint:
            return False
        entry = self._approvals.pop(fingerprint, None)
        if entry is not None:
            expiry, granted_task = entry
            if expiry > time.monotonic() and granted_task == task_id:
                return True
        # 回溯批量授权：同任务、同 scope、未过期则放行（不消耗，窗口内可重复）
        if not scope:
            return False
        scope_expiry = self._scope_grants.get((task_id, scope))
        if scope_expiry is None:
            return False
        if scope_expiry <= time.monotonic():
            self._scope_grants.pop((task_id, scope), None)
            return False
        return True

    def clear_approvals(self, task_id: Optional[str] = None) -> None:
        """清除未使用的通行证与批量授权（拒绝或任务结束时调用）.

        Args:
            task_id: 给定时只保留「登记在其他任务名下」的通行证与批量授权；
                当前任务与未绑定任务的通行证都会被清除（拒绝必须失效到本次
                被拒绝的操作上）。None 表示清空全部.
        """
        if task_id is None:
            self._approvals.clear()
            self._scope_grants.clear()
            return
        self._approvals = {
            key: value
            for key, value in self._approvals.items()
            if value[1] and value[1] != task_id
        }
        self._scope_grants = {
            key: expiry
            for key, expiry in self._scope_grants.items()
            if key[0] and key[0] != task_id
        }

    def run_tool_result(
        self,
        tool_name: str,
        args: Dict[str, Any],
        result: Any,
    ) -> Any:
        """执行工具结果变换链.

        Args:
            tool_name: 工具名.
            args: 工具参数.
            result: 原始结果.

        Returns:
            变换后的结果；回调返回 ``None`` 视为不干预.
        """
        current = result
        for owner, callback in self._tool_result:
            try:
                updated = callback(ToolResult(tool_name, args, current))
            except Exception as exc:  # noqa: BLE001 - 变换失败退回原值
                _logger.warning("扩展 %s 的结果变换失败，已忽略: %s", owner, exc)
                continue
            if updated is None:
                continue
            if isinstance(updated, ToolResult):
                current = updated.result
            else:
                current = updated
        return current

    def run_llm_request(self, request: LlmRequest) -> LlmRequest:
        """执行模型请求变换链.

        Args:
            request: 原始请求.

        Returns:
            变换后的请求.
        """
        current = request
        for owner, callback in self._llm_request:
            try:
                updated = callback(current)
            except Exception as exc:  # noqa: BLE001 - 变换失败退回原值
                _logger.warning("扩展 %s 的请求变换失败，已忽略: %s", owner, exc)
                continue
            if updated is None:
                continue
            if isinstance(updated, LlmRequest):
                current = updated
            else:
                _logger.warning("扩展 %s 的请求变换返回了非法类型，已忽略", owner)
        return current

    def collect_prompt_blocks(self) -> List[PromptBlock]:
        """收集当前生效的插件提示词块.

        Returns:
            提示词块列表；文本为空的块被跳过.
        """
        blocks: List[PromptBlock] = []
        for owner, name, factory in self._prompt_blocks:
            try:
                text = factory()
            except Exception as exc:  # noqa: BLE001 - 单块失败不影响其他块
                _logger.warning("扩展 %s 的提示词块 %s 生成失败: %s", owner, name, exc)
                continue
            if text is None:
                continue
            rendered = str(text).strip()
            if len(rendered) > _MAX_PROMPT_BLOCK_CHARS:
                _logger.warning(
                    "扩展 %s 的提示词块 %s 过长（%d 字符），已截断到 %d 字符",
                    owner,
                    name,
                    len(rendered),
                    _MAX_PROMPT_BLOCK_CHARS,
                )
                rendered = rendered[:_MAX_PROMPT_BLOCK_CHARS] + "\n…（已截断）"
            if rendered:
                blocks.append(PromptBlock(name=f"{owner}:{name}", text=rendered))
        return blocks

    # ---- 查询 -----------------------------------------------------------

    @property
    def loaded_names(self) -> List[str]:
        """返回已加载插件名列表."""
        return sorted(self._loaded)
