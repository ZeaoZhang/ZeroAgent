"""Agent 配置系统.

默认配置优先读取项目根目录的 config.yaml；ZA_CONFIG_PATH 仅作为显式覆盖。
支持三种配置来源（优先级从高到低）:
    1. 代码直接构造 AgentConfig(...)
    2. ZA_CONFIG_PATH 或项目 config.yaml → AgentConfig.from_yaml(path)
    3. 环境变量 → AgentConfig.from_env()

LLMBackendConfig: 单个 LLM 后端的连接和参数配置.
AgentConfig: 顶层 agent 配置.
"""

from __future__ import annotations
import logging
import re

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from zero_agent.core.exceptions import ConfigError

# 配置文件 mtime 缓存，用于热加载检测
_config_mtime: dict[str, int] = {}

_CHINESE_MODEL_HINTS = ("glm", "minimax", "kimi", "qwen", "deepseek")

_logger = logging.getLogger("zero_agent.config")

# 布尔配置项的字符串写法：YAML 里写成 "false" 时不能被当成 True
_FALSE_WORDS = frozenset({"false", "no", "off", "0", "none", ""})


def _as_bool(value: object, default: bool) -> bool:
    """把配置值转成布尔，字符串按常见写法解析.

    ``bool("false")`` 是 True，直接转型会让 ``enabled: "false"`` 静默失效。

    Args:
        value: 配置值.
        default: 值为 None 时的默认值.

    Returns:
        解析后的布尔值.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_WORDS
    _logger.warning("扩展配置项期望布尔值，收到 %r，已按 True 处理", value)
    return True


def _as_str_list(value: object, field_name: str) -> list[str]:
    """把配置值转成字符串列表.

    单个字符串按「一项」处理；直接 ``list("abc")`` 会变成逐字符的列表，
    那样配置的路径前缀会静默失效。

    Args:
        value: 配置值.
        field_name: 字段名，用于告警.

    Returns:
        字符串列表.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    _logger.warning("扩展配置项 %s 期望字符串列表，收到 %r，已忽略", field_name, value)
    return []


def _config_path_key(path: str | Path) -> str:
    """Return the stable key used for config mtime tracking."""

    return str(Path(path).expanduser())


def _read_config_mtime(path: str | Path) -> Optional[int]:
    """Return a config file mtime, or None when the file is unavailable."""

    try:
        return os.stat(_config_path_key(path)).st_mtime_ns
    except OSError:
        return None


def _seed_config_mtime(path: str | Path, *, mtime: Optional[int] = None) -> None:
    """Record the current mtime baseline for a loaded config file."""

    current_mtime = _read_config_mtime(path) if mtime is None else mtime
    if current_mtime is not None:
        _config_mtime[_config_path_key(path)] = current_mtime


def _commit_config_mtime(path: str | Path, *, mtime: Optional[int] = None) -> None:
    """Commit a successfully-applied hot reload mtime baseline."""

    _seed_config_mtime(path, mtime=mtime)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def project_root() -> Path:
    """Return the ZeroAgent project root for project-local defaults."""
    return PROJECT_ROOT


def default_config_path() -> Path:
    """Return the default config path, preferring project-local config.yaml.

    ZA_CONFIG_PATH remains an explicit override for temporary test/dev runs.
    """
    env_path = os.environ.get("ZA_CONFIG_PATH")
    if env_path:
        return Path(env_path).expanduser()
    return PROJECT_ROOT / "config.yaml"


def load_default_config(*, seed_mtime: bool = True, require_explicit: bool = False) -> "AgentConfig":
    """Load the default configuration.

    With require_explicit, an explicitly selected ZA_CONFIG_PATH must be readable.
    """
    path = default_config_path()
    if (require_explicit and os.environ.get("ZA_CONFIG_PATH")) or path.is_file():
        config = AgentConfig.from_yaml(path, seed_mtime=seed_mtime)
    else:
        config = AgentConfig.from_env()
    config._source_path = _config_path_key(path)  # type: ignore[attr-defined]
    return config


@dataclass
class LLMBackendConfig:
    """单个 LLM 后端的完整配置.

    Attributes:
        name: 后端别名.
        provider: litellm provider 标识 (如 "anthropic", "openai", "deepseek").
        api_key: API 密钥.
        api_base: API 基础 URL.
        model: 模型 ID.
        context_window: 上下文窗口大小.
        context_budget_tokens: 本地历史裁剪的软 token 预算，未设置时按窗口 50% 推导.
        tool_output_max_chars: 单条 tool 输出与 `<tool_result>` 标签保留的最大字符数.
        max_tokens: 单次响应最大 token 数.
        temperature: 采样温度 0-2.
        reasoning_effort: 推理力度 (none/minimal/low/medium/high/xhigh).
        thinking_type: 思考类型，如 "enabled"；显式配置时按请求协议透传.
        thinking_budget_tokens: 思考 token 预算.
        vision: 是否允许该 backend 接收图片请求.
        vision_model: 视觉请求的可选模型覆盖，未设置时使用 model.
        vision_max_tokens: 视觉请求的最大输出 token 数.
        vision_detail: 视觉细节级别 (auto/low/high).
        vision_max_pixels: 本地图片预处理的最大像素数.
        vision_max_bytes: 本地图片编码后的目标字节上限；超过时降质量/降尺寸.
        max_retries: HTTP 请求失败最大重试次数.
        connect_timeout: TCP 连接超时秒数.
        read_timeout: 读取超时秒数.
        proxy: HTTP 代理 URL.
        stream: 是否启用 SSE 流式响应.
        verify: SSL 证书验证.
        litellm_settings: LiteLLM per-request settings such as drop_params.
    """

    name: str
    provider: str
    api_key: str
    api_base: str
    model: str = ""
    context_window: int = 30000
    context_budget_tokens: Optional[int] = None
    tool_output_max_chars: int = 4000
    max_tokens: Optional[int] = None
    temperature: float = 1.0
    reasoning_effort: Optional[str] = None
    thinking_type: Optional[str] = None
    thinking_budget_tokens: Optional[int] = None
    vision: bool = False
    vision_model: Optional[str] = None
    vision_max_tokens: Optional[int] = 1024
    vision_detail: str = "auto"
    vision_max_pixels: int = 1_440_000
    vision_max_bytes: int = 500_000
    max_retries: int = 4
    connect_timeout: int = 5
    read_timeout: int = 30
    proxy: Optional[str] = None
    extra_headers: Optional[dict] = None
    stream: bool = True
    verify: bool = True
    service_tier: Optional[str] = None
    health_check_interval: int = 60
    spring_back_multiplier: float = 1.0  # spring-back 定时器乘数
    api_mode: str = "chat_completions"  # "chat_completions" | "responses"
    tool_protocol: str = "native"  # "native" | "text"
    litellm_settings: Optional[dict] = None


@dataclass
class AgentConfig:
    """顶层 Agent 配置，聚合 LLM 后端和工作环境参数.

    Attributes:
        llm_backends: 所有可用的 LLM 后端配置字典，key 为后端的 name.
        default_backend: 默认使用的后端 name.
        max_turns: Agent 单次任务最大轮次上限.
        workspace_dir: 工作目录.
        memory_dir: 记忆文件存储目录.
        sessions_dir: 会话历史日志存储目录.
        verbose: 是否输出详细日志.
        language: 界面语言 "auto" | "zh" | "en".
        incremental_output: 是否增量输出流式内容到 UI.
        log_dir: LLM 调用日志目录.
        litellm_model_cost_map: LiteLLM 模型价格/上下文窗口表缓存路径.
        extensions_enabled: 是否加载外部插件与能力类扩展（skill / MCP）；
            安全类扩展（permission_gate）始终生效.
        extensions_home: 扩展根目录，None 时使用 ``~/.zeroagent``.
        extensions_protected_writes: 额外的受保护写入前缀，修改前需人类同意.
        extra_write_roots: 附加的沙箱可写根，来自 ``extensions.write_roots``
            （支持 ``~`` 与相对配置目录的路径）与 runner 运行时注入（如 reflect
            模块 WRITE_ROOTS 声明的报告目录）.
        browser_tools: 浏览器工具加载模式 "auto" | "on" | "off"；默认 auto，
            仅在 [browser] 可选运行时可用时注册.
        sandbox_mode: code_run 的进程沙箱模式 "off" | "auto" | "macos" | "linux".
        permission_mode: 工具门控模式 "ask" | "full"；full 绕过全部扩展门控.
        extensions_hot_reload: 任务结束后自动同步 plugin / mcp.json 变化.
        extensions_core_restart: 允许核心 Python 代码变化后热重启（任务边界
            不自动执行；手动 ``/update workflow`` 或下一次启动生效）.
        safety_protected_paths: 追加到不可逆破坏底线的写入保护路径
            (``safety.protected_paths``)；默认清单见 ``zero_agent.core.safety``.
        safety_allow_paths: 从底线里解禁的路径（``safety.allow_paths``），
            用于把某个数据目录交给 agent 管理.
    """

    llm_backends: dict[str, LLMBackendConfig] = field(default_factory=dict)
    default_backend: str = "default"
    max_turns: int = 80
    workspace_dir: str = "./workspace"
    memory_dir: str = "./memory"
    sessions_dir: str = "./workspace/sessions"
    verbose: bool = True
    language: str = "auto"
    incremental_output: bool = False
    failover_backends: list[str] = field(default_factory=list)
    log_dir: Optional[str] = None
    peer_hint: bool = False
    enable_worldline: bool = False
    litellm_model_cost_map: Optional[str] = None
    langfuse: Optional[dict] = None
    extensions_enabled: bool = True
    extensions_home: Optional[str] = None
    extensions_protected_writes: list[str] = field(default_factory=list)
    extra_write_roots: list[str] = field(default_factory=list)
    browser_tools: str = "auto"
    sandbox_mode: str = "auto"
    permission_mode: str = "full"
    extensions_hot_reload: bool = True
    extensions_core_restart: bool = True
    safety_protected_paths: list[str] = field(default_factory=list)
    safety_allow_paths: list[str] = field(default_factory=list)

    @property
    def resolved_language(self) -> str:
        """解析系统提示词和 handler 消息的语言.

        "auto" 时依次尝试:
            1. 系统 locale（含 zh/chinese → zh）
            2. 模型类型（国产模型 → zh）
            3. 默认 en

        Returns:
            "zh" 或 "en".
        """
        if self.language != "auto":
            return self.language

        try:
            import locale
            sys_locale = (locale.getlocale()[0] or "").lower()
            if any(k in sys_locale for k in ("zh", "chinese")):
                return "zh"
        except Exception:
            pass

        # 2. 模型类型：与 resolved_tool_language 同口径。缺了这一步会出现
        # 「工具描述中文、系统提示词英文」的分裂，中文 locale 缺失时尤甚。
        for backend in self.llm_backends.values():
            if any(k in backend.model.lower() for k in _CHINESE_MODEL_HINTS):
                return "zh"

        return "en"

    @property
    def resolved_tool_language(self) -> str:
        """解析工具描述的语言.

        国产模型用中文，国际模型默认英文。
        显式设置 language 时覆盖此行为.

        Returns:
            "zh" 或 "en".
        """
        if self.language != "auto":
            return self.language

        for backend in self.llm_backends.values():
            model_lower = backend.model.lower()
            if any(k in model_lower for k in _CHINESE_MODEL_HINTS):
                return "zh"
        return "en"

    def resolved_tool_language_for_backend(self, backend_name: str) -> str:
        """Resolve the tool-protocol language for one configured backend.

        Args:
            backend_name: Backend name from ``llm_backends``.

        Returns:
            ``"zh"`` for configured Chinese-model backends, otherwise ``"en"``.
        """
        if self.language != "auto":
            return self.language

        backend = self.llm_backends.get(backend_name)
        model_lower = (backend.model if backend is not None else "").lower()
        if any(k in model_lower for k in _CHINESE_MODEL_HINTS):
            return "zh"
        return "en"

    def validate(self) -> None:
        """Reject invalid backend selection before creating LLM sessions."""
        if not self.llm_backends:
            raise ConfigError("no LLM backends configured")
        if self.default_backend == "":
            self.default_backend = next(iter(self.llm_backends))
        elif self.default_backend not in self.llm_backends:
            available = ", ".join(sorted(self.llm_backends))
            raise ConfigError(
                f"invalid default backend '{self.default_backend}'; available: {available}"
            )
        for name in self.failover_backends:
            if name not in self.llm_backends:
                available = ", ".join(sorted(self.llm_backends))
                raise ConfigError(
                    f"invalid failover backend '{name}'; available: {available}"
                )


    @classmethod
    def from_yaml(
        cls,
        path: str | Path,
        *,
        seed_mtime: bool = True,
    ) -> "AgentConfig":
        """从 YAML 配置文件加载 Agent 配置.

        YAML 格式示例:
            llm_backends:
              default:
                provider: anthropic
                api_key: sk-ant-xxx
                api_base: https://api.anthropic.com
                model: claude-sonnet-4-6
            max_turns: 80

        相对路径 (workspace_dir, memory_dir, sessions_dir, log_dir)
        会自动基于配置文件所在目录解析为绝对路径.

        Args:
            path: YAML 文件路径.
            seed_mtime: 是否把该文件当前 mtime 作为热重载基线.

        Returns:
            解析后的 AgentConfig 实例.

        Raises:
            ImportError: 未安装 yaml 库（pip install pyyaml）.
            FileNotFoundError: 配置文件不存在.
        """
        import yaml

        path_key = _config_path_key(path)
        with open(path_key, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        config = cls._from_dict(data)
        config._resolve_paths(os.path.dirname(os.path.abspath(path_key)))
        config._source_path = path_key  # type: ignore[attr-defined]
        mtime = _read_config_mtime(path_key)
        if mtime is not None:
            config._source_mtime_ns = mtime  # type: ignore[attr-defined]
            if seed_mtime:
                _seed_config_mtime(path_key, mtime=mtime)
        return config

    def _resolve_paths(self, base_dir: str) -> None:
        """将相对路径字段基于 base_dir 解析为绝对路径.

        仅处理非空且非绝对路径的字段。已为绝对路径的值保持不变。

        Args:
            base_dir: 基准目录（通常为配置文件所在目录）.
        """
        for attr in (
            "workspace_dir",
            "memory_dir",
            "sessions_dir",
            "log_dir",
            "litellm_model_cost_map",
        ):
            val = getattr(self, attr)
            if val and not os.path.isabs(val):
                setattr(self, attr, os.path.normpath(os.path.join(base_dir, val)))

        # extra_write_roots 是列表且常写成 ``~/.zeroagent``：不展开 ``~`` 就
        # 会被沙箱的 ``_normalize_root`` 当成相对路径直接丢弃（静默失效）。
        roots: list[str] = []
        for raw in self.extra_write_roots:
            expanded = os.path.expanduser(str(raw))
            if not os.path.isabs(expanded):
                expanded = os.path.join(base_dir, expanded)
            roots.append(os.path.normpath(expanded))
        self.extra_write_roots = roots

    @classmethod
    def from_env(cls) -> "AgentConfig":
        """从环境变量构建最小可用配置.

        读取的环境变量:
            ZA_LLM_PROVIDER  — 后端类型 (默认 "anthropic")
            ZA_LLM_API_KEY   — API 密钥
            ZA_LLM_API_BASE  — API 基础 URL
            ZA_LLM_MODEL     — 模型 ID
            ZA_MAX_TURNS     — 最大轮次 (默认 80)
            ZA_WORKSPACE_DIR — 工作目录 (默认 "./workspace")
            ZA_MEMORY_DIR    — 记忆目录 (默认 "./memory")

        Returns:
            从环境变量构建的 AgentConfig.
        """
        provider = os.environ.get("ZA_LLM_PROVIDER", "anthropic")
        api_key = os.environ.get("ZA_LLM_API_KEY", "")
        api_base = os.environ.get("ZA_LLM_API_BASE", "https://api.anthropic.com")
        model = os.environ.get("ZA_LLM_MODEL", "")
        api_mode = os.environ.get("ZA_LLM_API_MODE", "chat_completions")
        if api_mode not in ("chat_completions", "responses"):
            from zero_agent.core.exceptions import ConfigError
            raise ConfigError(
                f"ZA_LLM_API_MODE 不支持: {api_mode!r} (允许: chat_completions | responses)"
            )
        tool_protocol = os.environ.get("ZA_LLM_TOOL_PROTOCOL", "native")
        if tool_protocol not in ("native", "text"):
            from zero_agent.core.exceptions import ConfigError
            raise ConfigError(
                f"ZA_LLM_TOOL_PROTOCOL 不支持: {tool_protocol!r} (允许: native | text)"
            )
        max_turns = int(os.environ.get("ZA_MAX_TURNS", "80"))
        workspace_dir = os.environ.get("ZA_WORKSPACE_DIR", "./workspace")
        memory_dir = os.environ.get("ZA_MEMORY_DIR", "./memory")
        sessions_dir = os.environ.get("ZA_SESSIONS_DIR", "./workspace/sessions")
        language = os.environ.get("ZA_LANG", "auto")
        peer_hint = os.environ.get("ZA_PEER_HINT", "").lower() in ("1", "true", "yes", "on")
        litellm_model_cost_map = os.environ.get("ZA_LITELLM_MODEL_COST_MAP") or None
        permission_mode = _parse_permission_mode(
            os.environ.get("ZA_PERMISSION_MODE") or None,
        )
        hot_reload = _as_bool(os.environ.get("ZA_HOT_RELOAD") or None, True)
        core_restart = _as_bool(os.environ.get("ZA_CORE_RESTART") or None, True)

        config = cls(
            llm_backends={
                "default": LLMBackendConfig(
                    name="default",
                    provider=provider,
                    api_key=api_key,
                    api_base=api_base,
                    model=model,
                    api_mode=api_mode,
                    tool_protocol=tool_protocol,
                )
            },
            default_backend="default",
            max_turns=max_turns,
            workspace_dir=workspace_dir,
            memory_dir=memory_dir,
            sessions_dir=sessions_dir,
            language=language,
            peer_hint=peer_hint,
            litellm_model_cost_map=litellm_model_cost_map,
            permission_mode=permission_mode,
            extensions_hot_reload=hot_reload,
            extensions_core_restart=core_restart,
        )
        config._resolve_paths(os.getcwd())
        return config

    @classmethod
    def _from_dict(cls, data: dict, *, resolve_credentials: bool = True) -> "AgentConfig":
        """Build AgentConfig from parsed YAML data."""
        data = data or {}
        extensions_data = data.get("extensions") or {}
        if not isinstance(extensions_data, dict):
            extensions_data = {}
        permissions_data = data.get("permissions") or {}
        if not isinstance(permissions_data, dict):
            permissions_data = {}
        safety_data = data.get("safety") or {}
        if not isinstance(safety_data, dict):
            safety_data = {}
        backends: dict[str, LLMBackendConfig] = {}
        env_pattern = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
        for name, cfg in data.get("llm_backends", {}).items():
            backend_data = dict(cfg or {})
            api_key = backend_data.get("api_key")
            if resolve_credentials and isinstance(api_key, str):
                match = env_pattern.fullmatch(api_key)
                if match:
                    env_name = match.group(1)
                    resolved = os.environ.get(env_name, "")
                    if not resolved:
                        raise ConfigError(f"missing environment variable: {env_name}")
                    backend_data["api_key"] = resolved
            backends[name] = LLMBackendConfig(name=name, **backend_data)

        return cls(
            llm_backends=backends,
            default_backend=data.get("default_backend", "default"),
            max_turns=data.get("max_turns", 80),
            workspace_dir=data.get("workspace_dir", "./workspace"),
            memory_dir=data.get("memory_dir", "./memory"),
            sessions_dir=data.get("sessions_dir", "./workspace/sessions"),
            verbose=data.get("verbose", True),
            language=data.get("language", "auto"),
            incremental_output=data.get("incremental_output", False),
            failover_backends=data.get("failover_backends", []),
            log_dir=data.get("log_dir"),
            peer_hint=data.get("peer_hint", False),
            enable_worldline=data.get("enable_worldline", False),
            litellm_model_cost_map=data.get("litellm_model_cost_map"),
            langfuse=data.get("langfuse"),
            extensions_enabled=_as_bool(
                extensions_data.get("enabled"), True,
            ),
            extensions_home=extensions_data.get("home"),
            extensions_protected_writes=_as_str_list(
                extensions_data.get("protected_writes"), "protected_writes",
            ),
            extra_write_roots=_as_str_list(
                extensions_data.get("write_roots"), "write_roots",
            ),
            browser_tools=_parse_browser_tools_mode(
                extensions_data.get("browser", "auto"),
            ),
            sandbox_mode=_parse_sandbox_mode(extensions_data.get("sandbox")),
            permission_mode=_parse_permission_mode(permissions_data.get("mode")),
            extensions_hot_reload=_as_bool(
                extensions_data.get("hot_reload"), True,
            ),
            extensions_core_restart=_as_bool(
                extensions_data.get("core_restart"), True,
            ),
            safety_protected_paths=_as_str_list(
                safety_data.get("protected_paths"), "protected_paths",
            ),
            safety_allow_paths=_as_str_list(
                safety_data.get("allow_paths"), "allow_paths",
            ),
        )


STORAGE_PATH_ENV = {
    "memory_dir": "ZA_MEMORY_DIR",
    "workspace_dir": "ZA_WORKSPACE_DIR",
    "sessions_dir": "ZA_SESSIONS_DIR",
}


def storage_config(data: dict | None, config_path: Path) -> AgentConfig:
    """Resolve runtime storage paths without constructing any model backends."""
    if data is None:
        values = {key: os.environ[env] for key, env in STORAGE_PATH_ENV.items() if env in os.environ}
        base = Path.cwd()
    else:
        extensions = data.get("extensions")
        if extensions is None:
            extensions = {}
        if not isinstance(extensions, dict):
            raise ValueError("Invalid extensions configuration")
        keys = (*STORAGE_PATH_ENV, "log_dir")
        values = {key: data[key] for key in keys if key in data}
        values["extensions_home"] = extensions.get("home")
        base = config_path.absolute().parent
    if any(
        (value is not None or key in STORAGE_PATH_ENV)
        and (not isinstance(value, str) or "\x00" in value or (key in STORAGE_PATH_ENV and not value))
        for key, value in values.items()
    ):
        raise ValueError("Invalid configured storage path")
    config = AgentConfig(**values)
    config._resolve_paths(str(base))
    return config


def _parse_browser_tools_mode(value: object) -> str:
    """解析 ``extensions.browser``.

    ``auto`` registers the browser tools only when the optional runtime imports;
    ``on`` requires them; ``off`` never registers them. YAML 1.1 may turn
    unquoted on/off into booleans, so booleans are accepted as aliases.

    Args:
        value: 配置值.

    Returns:
        ``auto`` / ``on`` / ``off``.
    """
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)):
        return "on" if value else "off"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "auto":
            return "auto"
        if normalized in {"on", "true", "yes", "1"}:
            return "on"
        if normalized in {"off", "false", "no", "0", "none", ""}:
            return "off"
    _logger.warning(
        "extensions.browser 期望 auto/on/off，收到 %r，已按 auto 处理",
        value,
    )
    return "auto"


PERMISSION_MODES = frozenset({"ask", "full"})
"""合法的 ``permissions.mode`` 取值."""


def normalize_permission_mode(value: object, *, default: str = "full") -> str:
    """把任意配置/环境值归一为 ``ask`` 或 ``full``.

    这里是权限模式的唯一归一入口：配置解析、扩展运行时与 ``/permissions``
    命令都走它，避免三处各自的默认值或校验规则漂移。

    Args:
        value: 原始值.
        default: ``value`` 为 None 时的返回值.

    Returns:
        ``ask`` 或 ``full``；非法值回退 ``ask``（安全侧）.
    """
    if value is None:
        return default if default in PERMISSION_MODES else "ask"
    normalized = str(value).strip().lower()
    return normalized if normalized in PERMISSION_MODES else "ask"


def _parse_permission_mode(value: object) -> str:
    """解析 ``permissions.mode``.

    缺省是全权限模式；非法值回退 ``ask``（安全侧），并留下告警，避免
    ``permissions: {mode: fulll}`` 静默变成免审批。

    Args:
        value: 配置值.

    Returns:
        ``ask`` 或 ``full``.
    """
    mode = normalize_permission_mode(value, default="full")
    if value is not None and str(value).strip().lower() not in PERMISSION_MODES:
        _logger.warning(
            "permissions.mode 期望 ask/full，收到 %r，已按 ask 处理",
            value,
        )
    return mode


def _parse_sandbox_mode(value: object) -> str:
    """解析 ``extensions.sandbox``.

    合法值交由 ``core.policy.sandbox.resolve_mode`` 统一归一；这里只负责把
    YAML 里写成布尔/数字的误配置变成可读的空值，避免 ``True`` 变成 ``"true"``
    后悄悄落回 ``off`` 而无任何提示。

    Args:
        value: 配置值.

    Returns:
        ``auto`` 或原始的模式字符串.
    """
    if value is None:
        return "auto"
    if isinstance(value, bool):
        # YAML 1.1 会把 off/on/yes/no 解析成布尔：`sandbox: off` 拿到的是 False。
        # False 就是 off，不需要告警；True 没有对应模式，告警并回退。
        if value:
            _logger.warning(
                "extensions.sandbox 收到布尔 True（YAML 里的 on/yes），"
                "没有对应模式，已按 off 处理；请写 auto/macos/linux",
            )
        return "off"
    if not isinstance(value, str):
        _logger.warning(
            "extensions.sandbox 期望字符串（off/auto/macos/linux），收到 %r，已按 off 处理",
            value,
        )
        return "off"
    return value.strip().lower() or "off"


def reload_config_if_changed(config_path: str) -> Optional[AgentConfig]:
    """若配置文件自上次读取以来已更改，则重新加载并返回新配置.

    通过比较文件 mtime 检测变更，仅在文件内容变化时重新读取，
    避免不必要的 I/O. The caller commits the new mtime only after the
    parsed config has been fully applied.

    Args:
        config_path: YAML 配置文件路径.

    Returns:
        新的 AgentConfig 如果文件已变更，否则 None.
    """
    path_key = _config_path_key(config_path)
    mtime = _read_config_mtime(path_key)
    if mtime is None:
        return None

    current = _config_mtime.get(path_key)
    if current == mtime:
        return None

    return AgentConfig.from_yaml(path_key, seed_mtime=False)
