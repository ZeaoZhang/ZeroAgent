"""MCP 接入扩展：读取单个 ``mcp.json``，把外部工具注册进 ToolRegistry.

设计约束（见 ``docs/extension-design.md`` 第七节）:

- 单文件 ``~/.zeroagent/mcp.json``，使用社区标准的 ``mcpServers`` 键.
- 靠字段形状判断传输方式：有 ``command`` → stdio；有 ``url`` → Streamable HTTP.
- 支持 ``${ENV_NAME}`` 环境变量替换和远端 OAuth.
- 工具名统一加前缀 ``mcp__<server>__<tool>``，避免与内置工具重名.
- 不依赖 MCP SDK；两种传输共用工具发现、选择和注册逻辑.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from zero_agent.extensions.mcp_errors import McpError


_logger = logging.getLogger("zero_agent.extensions.mcp")

_PROTOCOL_VERSION = "2024-11-05"
_DEFAULT_TIMEOUT = 10.0
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# 工具名只允许这些字符，超长截断，避免生成非法的 function name
_NAME_PATTERN = re.compile(r"[^A-Za-z0-9_-]")
_MAX_TOOL_NAME = 64
# 暴露给模型的完整名字上限（含 mcp__<server>__ 前缀与冲突后缀）
_MAX_EXPOSED_NAME = 64

# 进程退出时统一关闭，避免残留子进程
_live_clients: List["StdioMcpClient"] = []


def _close_all() -> None:
    """关闭全部 MCP 子进程."""
    for client in list(_live_clients):
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响退出
            pass
    _live_clients.clear()


atexit.register(_close_all)


class _HttpConfig(dict):
    """Carry substituted credential values alongside effective remote settings."""

    def __init__(self) -> None:
        super().__init__()
        self.sensitive_values: set[str] = set()


def _expand_env(value: Any, *, strict: bool, secrets: set[str] | None = None) -> Any:
    """递归替换字符串中的 ``${ENV}``.

    Args:
        value: 任意 JSON 值.

    Returns:
        替换后的值；本地配置允许空值，远程配置不降级成匿名访问.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            result = os.environ.get(match.group(1), "")
            if strict and not result:
                raise McpError("missing MCP environment variable")
            if secrets is not None:
                secrets.add(result)
            return result

        return _ENV_PATTERN.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(item, strict=strict, secrets=secrets) for item in value]
    if isinstance(value, dict):
        return {
            key: _expand_env(item, strict=strict, secrets=secrets)
            for key, item in value.items()
        }
    return value


def read_servers(home: Path) -> dict[str, dict]:
    """Read all entries, including disabled ones, without resolving any secrets."""
    try:
        data = json.loads((home / "mcp.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise McpError("cannot read mcp.json; check permissions and JSON") from None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise McpError("mcp.json must contain a mcpServers object")
    return {name: cfg if isinstance(cfg, dict) else {} for name, cfg in servers.items()}


def enabled(server: dict) -> bool:
    return server.get("enabled", True) is True and server.get("disabled", False) is False


def effective_config(raw: dict) -> dict:
    """Resolve and validate an entry without connecting or starting a process."""
    if transport(raw) == "http":
        server = _HttpConfig()
        for key, value in raw.items():
            secrets = server.sensitive_values if key in {"url", "headers", "oauth"} else None
            server[key] = _expand_env(value, strict=True, secrets=secrets)
    else:
        server = _expand_env(raw, strict=False)
    validate_config(server)
    return server


def stdio_executable(server: dict) -> str | None:
    """Look up the configured executable without starting the stdio server."""
    path = os.environ.get("PATH", os.defpath)
    # Windows environment names are case-insensitive, including configured overrides.
    for key, value in server.get("env", {}).items():
        if (key.upper() if os.name == "nt" else key) == "PATH":
            path = str(value)
    return _find_stdio_executable(server["command"], server.get("cwd"), path)


def _find_stdio_executable(command: str, cwd: str | None, path: str) -> str | None:
    if cwd or not path:
        directory = Path(cwd or ".").absolute()
        if cwd and not directory.is_dir():
            return None
        if os.path.dirname(command):
            command = str(directory / command)
        path = os.pathsep.join(str(directory / entry) for entry in path.split(os.pathsep))
    executable = shutil.which(command, path=path)
    if executable is None or os.path.isabs(executable):
        return executable
    return str(Path(executable).absolute())


def load_config(home: Optional[Path]) -> Dict[str, Any]:
    """读取 ``mcp.json``.

    Args:
        home: 扩展根目录.

    Returns:
        ``mcpServers`` 映射；文件不存在或损坏时返回空字典.
    """
    if home is None:
        return {}
    try:
        servers = read_servers(Path(home))
    except McpError as exc:
        _logger.warning("%s", exc)
        return {}
    result = {}
    for name, cfg in servers.items():
        if enabled(cfg):
            try:
                result[name] = effective_config(cfg)
            except McpError as exc:
                _logger.warning("MCP server %s: %s", sanitize_tool_name(name), exc)
    return result


class _LineReader:
    """后台按行读取子进程输出，跨平台且不受半行影响.

    之前用 select + readline：文本缓冲已经吃掉数据时 fd 可能不可读，
    造成假超时；Windows 管道也不支持 select。用线程 + 队列规避这两个问题。
    """

    _MAX_BUFFERED_LINES = 4096

    def __init__(self, stream: Any) -> None:
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue(
            maxsize=self._MAX_BUFFERED_LINES
        )
        self._eof = threading.Event()
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream: Any) -> None:
        try:
            for line in stream:
                try:
                    self._queue.put(line, timeout=5)
                except queue.Full:
                    # 消费端不读时主动停止，避免内存无界增长
                    break
        except Exception:  # noqa: BLE001 - 读取线程异常在取行时统一报告
            pass
        finally:
            self._eof.set()
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def read_line(self, timeout: float) -> str:
        """读取一行，超时或进程退出时抛异常."""
        if self._eof.is_set() and self._queue.empty():
            raise RuntimeError("MCP 进程已退出")
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            if self._eof.is_set():
                raise RuntimeError("MCP 进程已退出") from None
            raise TimeoutError("MCP 读取超时") from None
        if item is None:
            raise RuntimeError("MCP 进程已退出")
        return item


def sanitize_tool_name(raw: str) -> str:
    """把远端工具名清洗成合法的 function name.

    Args:
        raw: 远端工具名.

    Returns:
        仅含字母数字下划线连字符、长度不超过 64 的名称.
    """
    cleaned = _NAME_PATTERN.sub("_", str(raw or "")).strip("_")
    return (cleaned or "tool")[:_MAX_TOOL_NAME]


class McpClient(ABC):
    """Serialize requests per server, including pages of a single tool listing."""

    def __init__(self):
        self._lock = threading.RLock()

    @abstractmethod
    def start(self) -> None:
        """Initialize a session."""

    @abstractmethod
    def close(self) -> None:
        """Release the session."""

    @abstractmethod
    def _request(self, method: str, params: dict) -> dict:
        """Return the JSON-RPC result for the matching request."""

    def list_tools(self) -> list[dict]:
        with self._lock:
            tools = []
            params = {}
            seen = set()
            for _ in range(100):
                response = self._request("tools/list", params)
                page = response.get("tools")
                if not isinstance(page, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("name"), str)
                    or not item["name"].strip() for item in page
                ):
                    raise McpError("invalid MCP tools/list result")
                tools.extend(page)
                cursor = response.get("nextCursor")
                if cursor is None or cursor == "":
                    return tools
                if not isinstance(cursor, str) or cursor in seen:
                    raise McpError("invalid MCP tools/list cursor")
                seen.add(cursor)
                params = {"cursor": cursor}
            raise McpError("too many MCP tools/list pages")

    def call_tool(self, name: str, arguments: dict) -> str:
        try:
            with self._lock:
                response = self._request("tools/call", {"name": name, "arguments": arguments})
                return _render_content(response)
        except McpError as exc:
            return f"Error: {exc}"
        except Exception:
            return "Error: MCP 调用失败"


class StdioMcpClient(McpClient):
    """最小的同步 MCP stdio 客户端.

    只覆盖 ``initialize`` / ``tools/list`` / ``tools/call`` 三个方法，
    足以把外部工具注册进来。
    """

    def __init__(
        self,
        command: str,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        """记录启动参数（不启动进程）."""
        super().__init__()
        self.command = command
        self.args = list(args or [])
        # MCP subprocesses opt in to credentials individually through server.env.
        inherit = (
            "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "PATH",
            "SHELL", "TERM", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR",
            "APPDATA", "LOCALAPPDATA", "USERPROFILE", "COMSPEC", "PATHEXT",
        )
        self.env = {key: os.environ[key] for key in inherit if key in os.environ}
        self.env.update({
            str(k).upper() if os.name == "nt" else str(k): str(v)
            for k, v in (env or {}).items()
        })
        self.cwd = cwd or None
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader: Optional[_LineReader] = None
        self._next_id = 0

    # ---- 进程与协议 -----------------------------------------------------

    def start(self) -> None:
        """启动子进程并完成 MCP 握手.

        Raises:
            RuntimeError: 进程启动或握手失败.
        """
        executable = _find_stdio_executable(
            self.command, self.cwd, self.env.get("PATH", os.defpath),
        )
        if executable is None:
            raise McpError("MCP executable not found; check command, cwd and PATH")
        try:
            self._proc = subprocess.Popen(
                [executable, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
                cwd=self.cwd,
                text=True,
                bufsize=1,
            )
        except OSError:
            raise McpError("MCP process failed to start; check command and cwd") from None
        _live_clients.append(self)
        self._reader = _LineReader(self._proc.stdout)

        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "zeroagent", "version": "0.2.0"},
                },
            )
            self._notify("notifications/initialized", {})
        except Exception:
            # 握手失败必须回收子进程，否则会留下常驻孤儿进程
            self.close()
            raise

    def close(self) -> None:
        """终止子进程."""
        if self._proc is None:
            return
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except Exception:  # noqa: BLE001 - 关闭管道失败可忽略
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        except Exception:  # noqa: BLE001 - 进程可能已退出
            try:
                self._proc.kill()
                self._proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        self._proc = None
        self._reader = None
        if self in _live_clients:
            _live_clients.remove(self)

    # ---- 内部 -----------------------------------------------------------

    def _write(self, payload: Dict[str, Any]) -> None:
        """写入一行 JSON-RPC 消息."""
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("MCP 进程未启动")
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        """发送无需响应的通知."""
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """发送请求并等待匹配 id 的响应.

        Args:
            method: JSON-RPC 方法名.
            params: 参数.

        Returns:
            响应中的 ``result`` 字段.

        Raises:
            TimeoutError: 超时未收到响应.
            RuntimeError: 进程退出或返回错误.
        """
        self._next_id += 1
        request_id = self._next_id
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
        )
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP 请求 {method} 超时")
            message = self._read_message(remaining)
            if message.get("id") != request_id:
                # 通知或其他请求的响应，忽略
                continue
            if "error" in message:
                raise McpError("MCP request failed")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _read_message(self, timeout: float) -> Dict[str, Any]:
        """读取一行 JSON-RPC 消息.

        Args:
            timeout: 最长等待秒数.

        Returns:
            解析后的消息字典.

        Raises:
            TimeoutError: 超时.
            RuntimeError: 进程退出.
        """
        reader = self._reader
        if reader is None:
            raise RuntimeError("MCP 进程未启动")
        line = reader.read_line(timeout)
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            raise McpError("MCP 返回了非法 JSON") from None
        return message if isinstance(message, dict) else {}


def _content_items(response: dict) -> Iterator[tuple[bool, Any]]:
    content = response.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                text = item.get("type") == "text"
                yield text, item.get("text", "") if text else item.get("type")


def _render_content(response: Dict[str, Any]) -> str:
    """把 ``tools/call`` 结果渲染为文本.

    Args:
        response: ``result`` 字段.

    Returns:
        文本结果.
    """
    if response.get("isError"):
        prefix = "Error: "
    else:
        prefix = ""
    parts = [str(value) if text else f"[{value}]" for text, value in _content_items(response)]
    if not parts:
        return prefix + json.dumps(response, ensure_ascii=False)
    return prefix + "\n".join(parts)


def _fit_exposed_name(base: str, suffix: int) -> str:
    """把暴露名压到长度上限内，同时保留冲突后缀.

    Args:
        base: 基础名字（mcp__server__tool）.
        suffix: 冲突序号，1 表示不追加后缀.

    Returns:
        长度不超过 ``_MAX_EXPOSED_NAME`` 的名字.
    """
    tag = "" if suffix <= 1 else f"_{suffix}"
    limit = _MAX_EXPOSED_NAME - len(tag)
    return base[:limit] + tag


def transport(server: dict) -> str:
    if ("url" in server) == ("command" in server):
        return "invalid"
    return "http" if "url" in server else "stdio"


_EFFECTS = {"read", "write", "execute", "network", "memory", "user", "control", "unknown"}
_POLICY_FIELDS = ("effects", "write_path_keys", "execute_code_keys")


def _validate_policy(policy: dict) -> None:
    for key in _POLICY_FIELDS:
        value = policy.get(key, ())
        values = (value,) if isinstance(value, str) else value
        if not isinstance(values, (list, tuple)) or not all(
            isinstance(value, str) and value.strip() for value in values
        ):
            raise McpError(f"{key} must contain non-empty strings")
        if key == "execute_code_keys" and any(
            value != value.strip() or not value.isprintable() for value in values
        ):
            raise McpError("execute_code_keys must contain exact, printable argument names")
        if key == "effects" and not _EFFECTS.issuperset(values):
            raise McpError("invalid MCP tool effect")
    if "optional_write_paths" in policy and type(policy["optional_write_paths"]) is not bool:
        raise McpError("optional_write_paths must be a boolean")


def validate_config(server: dict) -> float:
    """Fail closed on ambiguous transports and malformed allowlists."""
    mode = transport(server)
    if mode == "invalid":
        raise McpError("configure exactly one of command or url")
    if mode == "http":
        from .mcp_http import validate_server

        try:
            validate_server(server)
        except ValueError:
            raise McpError("invalid MCP endpoint; use HTTPS") from None
    elif (not isinstance(server["command"], str) or not server["command"].strip()
          or not isinstance(server.get("args", []), list)
          or not isinstance(server.get("env", {}), dict)
          or (server.get("cwd") is not None and not isinstance(server["cwd"], str))
          or "oauth" in server or "headers" in server):
        raise McpError("invalid stdio MCP configuration")
    try:
        timeout = float(server.get("timeout", _DEFAULT_TIMEOUT))
    except (TypeError, ValueError, OverflowError):
        raise McpError("invalid MCP timeout") from None
    if not 0 < timeout <= 120:
        raise McpError("MCP timeout must be positive and at most 120 seconds")
    allowed = server.get("enabledTools", [])
    if not isinstance(allowed, list) or not all(isinstance(t, str) and t for t in allowed):
        raise McpError("enabledTools must be a list of tool names")
    policies = server.get("toolPolicies", {})
    if not isinstance(policies, dict) or not all(isinstance(p, dict) for p in policies.values()):
        raise McpError("toolPolicies must map tool names to objects")
    _validate_policy(server)
    for policy in policies.values():
        _validate_policy(policy)
    candidates = allowed if "enabledTools" in server else (None, *policies)
    for name in candidates:
        if name is not None and not enabled(policies.get(name, {})):
            continue
        policy = _policy(server, name)
        if "execute" in policy["effects"] and not policy["execute_code_keys"]:
            raise McpError("execute requires execute_code_keys")
    return timeout


def selected_tools(tools: list[dict], server: dict) -> list[dict]:
    """Match only exact, original names, never aliases or sanitized strings."""
    allowed = set(server["enabledTools"]) if "enabledTools" in server else None
    policies = server.get("toolPolicies", {})
    return [
        tool for tool in tools
        if (allowed is None or tool["name"] in allowed)
        and enabled(policies.get(tool["name"], {}))
    ]


def _policy(server: dict, name: str | None) -> dict:
    override = server.get("toolPolicies", {}).get(name, {})

    def strings(key: str) -> tuple[str, ...]:
        value = override.get(key, server.get(key, ()))
        if isinstance(value, str):
            return (value,)
        return tuple(value)

    return {
        "effects": strings("effects") or ("unknown",),
        "write_path_keys": strings("write_path_keys"),
        "execute_code_keys": strings("execute_code_keys"),
        "optional_write_paths": override.get("optional_write_paths", server.get("optional_write_paths")) is True,
    }


def _has_execute_arguments(args: dict, keys: tuple[str, ...]) -> bool:
    for key in keys:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            return False
    return bool(keys)


def _register_server(
    ctx: Any,
    server_name: str,
    config: Dict[str, Any],
    used_names: Optional[set[str]] = None,
) -> Tuple[int, Optional[McpClient]]:
    """连接一个 MCP server 并注册其工具.

    Args:
        ctx: 插件上下文.
        server_name: server 名（来自 ``mcpServers`` 的键）.
        config: 该 server 的配置.
        used_names: 跨 server 共享的已用名字集合，用于避免静默覆盖.

    Returns:
        ``(成功注册的工具数量, 客户端实例)``；跳过时客户端为 None.
    """
    timeout = validate_config(config)
    if not enabled(config) or config.get("enabledTools") == []:
        return 0, None
    client: McpClient
    if transport(config) == "http":
        from .mcp_http import HttpMcpClient

        client = HttpMcpClient(ctx.runtime.home, server_name, config, timeout)
    else:
        client = StdioMcpClient(
            command=config["command"],
            args=[str(item) for item in config.get("args", [])],
            env=config.get("env"),
            cwd=config.get("cwd"),
            timeout=timeout,
        )
    try:
        client.start()
        tools = selected_tools(client.list_tools(), config)
        if not tools:
            client.close()
            return 0, None
        return _register_tools(
            ctx, client, server_name, tools, used_names if used_names is not None else set(), config,
        )
    except Exception:
        client.close()
        raise


def _register_tools(
    ctx: Any,
    client: McpClient,
    server_name: str,
    tools: List[Dict[str, Any]],
    used_names: set[str],
    config: dict,
) -> Tuple[int, McpClient]:
    """把远端工具逐个注册进 registry.

    Args:
        ctx: 插件上下文.
        client: 已握手的 MCP 客户端.
        server_name: server 名.
        tools: ``tools/list`` 返回的工具列表.
        used_names: 跨 server 共享的已用名字集合.
        config: 本地副作用和逐工具策略.

    Returns:
        ``(成功注册的工具数量, 客户端实例)``.
    """
    registered = 0
    for tool in tools:
        remote_name = tool["name"]
        safe_server = sanitize_tool_name(server_name)
        safe_tool = sanitize_tool_name(remote_name)
        base = f"mcp__{safe_server}__{safe_tool}"
        suffix = 1
        exposed = _fit_exposed_name(base, suffix)
        while exposed in used_names:
            suffix += 1
            exposed = _fit_exposed_name(base, suffix)
        if suffix > 1:
            _logger.warning("MCP 工具名冲突，已追加后缀")
        used_names.add(exposed)
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}

        policy = _policy(config, remote_name)
        execution_keys = policy["execute_code_keys"] if "execute" in policy["effects"] else None

        def make_handler(name: str, keys: tuple[str, ...] | None):
            def call(arguments: Dict[str, Any]) -> str:
                if keys is not None and not _has_execute_arguments(arguments, keys):
                    return "Error: MCP execution requires all configured code arguments"
                return client.call_tool(name, arguments)

            return call

        ctx.tool(
            name=exposed,
            description=str(tool.get("description") or f"MCP {server_name} 工具"),
            parameters=schema,
            evidence_kind=None,
            category="mcp",
            **policy,
        )(make_handler(remote_name, execution_keys))
        registered += 1
    return registered, client


def setup(ctx: Any) -> Any:
    """安装 MCP 扩展.

    Args:
        ctx: 插件上下文（ExtensionContext）.

    Returns:
        卸载回调（关闭所有连接）；没有可用 server 时返回 None.
    """
    servers = load_config(getattr(ctx.runtime, "home", None))
    if not servers:
        return None

    clients: List[McpClient] = []
    used_names: set[str] = set()
    for server_name, config in servers.items():
        try:
            count, client = _register_server(
                ctx, server_name, config, used_names,
            )
            if client is not None:
                clients.append(client)
            if count:
                _logger.info("MCP server %s 注册了 %d 个工具", sanitize_tool_name(server_name), count)
        except Exception as exc:  # 单个 server 失败不影响其他；不记录命令、URL 或响应
            reason = str(exc) if isinstance(exc, McpError) else "check mcp.json and server availability"
            _logger.warning("MCP server %s 连接失败，已跳过: %s", sanitize_tool_name(server_name), reason)

    if not clients:
        return None

    def teardown() -> None:
        """关闭本运行时创建的全部 MCP 连接."""
        for client in list(clients):
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响卸载
                pass
        clients.clear()

    return teardown
