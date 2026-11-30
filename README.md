# ZeroAgent

ZeroAgent 是一个基于 `litellm` 的可复用自主 Agent 框架，采用 generator-based agent loop 的核心交互模式，同时把 LLM 后端、工具系统、记忆、插件、CLI 和反射式运行拆成可测试的模块。

## 特性

- **Generator-based Agent Loop**: LLM 调用和工具执行以 Python generator 流式产出状态，最终返回结构化结果。
- **多后端与容错**: 支持多个 LLM backend、运行时切换、failover 和 spring-back。
- **工具注册表**: `ToolRegistry.with_builtins()` 默认注册 12 个核心原子工具，并支持自定义工具注册。
- **双语自适应**: 系统提示、工具描述和 handler 消息支持中文、英文和自动语言选择。
- **文本工具调用回退**: 对不支持原生 tool calling 的模型，可从 XML/JSON 文本中解析工具调用。
- **记忆与压缩**: 分层记忆管理、历史标签压缩、消息裁剪和 OCR/视觉记忆扩展。
- **扩展体系**: `~/.zeroagent/extensions/` 下的插件提供工具、提示词与三类事件（通知/变换/门控）；外部 skill 目录原样复用，MCP 走单个 `mcp.json`；Langfuse tracing、project mode、worldline 是内置扩展。
- **UltraPlan 编排**: Python 脚本多 agent 编排，支持 Explore/Sweep/Hunt/Improve 模式。
- **持续子 Agent**: 基于文件 I/O 的持续子 agent 协作，支持 reply.txt 轮询和 conductor UI。
- **ACP 协议桥**: JSON-RPC over stdio 协议桥，支持外部编辑器/IDE 集成。
- **世界线回退**: 基于 checkpoint 树的文件编辑回退与对话恢复。
- **工程化测试**: pytest 测试覆盖 core、LLM、tools、memory、plugins 和 reflect 模块。

## 安装

```bash
git clone git@github.com:zhangzeao/ZeroAgent.git
cd ZeroAgent

python -m venv .venv
source .venv/bin/activate
./scripts/compile_prompt_catalogs.sh
pip install -e .
```

源码 checkout、测试和打包前需要 GNU gettext 提供 `msgfmt`；`.mo` 是编译生成文件，已被 Git 忽略，不提交。

运行环境:

- Python `>=3.11,<3.14`
- `litellm>=1.50`
- `requests>=2.28`

可选功能:

```bash
# Web2 / Tauri UI
pip install -e ".[ui]"

# Browser control runtime (optional web_* tool bundle)
pip install -e ".[browser]"
# Enable it with extensions.browser: auto (default) or true; see config.example.yaml.
# Then load/connect the bundled browser extension from:
# zero_agent/assets/tmwd_cdp_bridge

# PDF / Word / Excel / PPT 读取
pip install -e ".[docs]"
# web_search 默认走免 key 通道（AnySearch，失败回退 Exa MCP）；可选设置 BRAVE_SEARCH_API_KEY 使用 Brave Search API。

# OCR 与图像记忆
pip install -e ".[memory]"

# 记忆统计绘图
pip install -e ".[plot]"

# 安装全部可选功能
pip install -e ".[all-extras]"
```

## 工具清单

`ToolRegistry.with_builtins()` 默认只注册以下 12 个核心工具:

- `complete_task`
- `code_run`
- `file_read`
- `file_write`
- `file_patch`
- `find`
- `read_doc`
- `fetch`
- `web_search`
- `update_working_checkpoint`
- `start_long_term_update`
- `ask_user`

浏览器工具（`web_scan` / `web_execute_js` / `web_screenshot` / `web_tabs` / `web_cdp` / `web_input` / `web_network` / `web_intercept` / `web_wait` / `upload` / `download`）由可选能力扩展 `zero_agent/extensions/builtin/browser_tools.py` 加载，不再默认注册。`extensions.browser: auto`（默认）只在 `[browser]` runtime 可导入时注册；`true` 强制启用，`false` 关闭。

`search_web`、`vision`、`memory_plot`、`send_im` 是 ZeroAgent 的可选/实验性扩展模块，不会默认注册进 `with_builtins()`。用户上传的图片会以路径引用写入历史，并在 `vision: true` 的当前 backend 请求时展开为原生图片块；工具生成的截图/验证码也会在下一轮自动作为原生图片发送。`vision` 工具只在当前模型不支持视觉时才出现在工具列表里，用于读取图片路径。

### 自定义工具与任务证据

通过 `ToolRegistry.register(ToolDefinition(...))` 注册的工具，如果其成功结果需要被 `complete_task.evidence_refs` 引用，必须声明合法的 `evidence_kind`（`read`、`write`、`execute`、`web` 或 `verify`）。声明为上述类型的工具，handler 正常返回的普通字符串/字典会记录为 `success`；结果字典显式返回 `status=error` 或 `status=interrupt` 时记录为失败。未声明证据类型的自定义工具会保守地保持任务为 `OPEN`，不会将任务推进到要求证据引用的 `EXECUTING` 状态；`memory`、`user` 和 `system` 类型也不会触发该推进。

## 配置

推荐先运行配置向导:

```bash
zero-agent-configure
```

也可以使用环境变量:

```bash
export ZA_LLM_PROVIDER=anthropic
export ZA_LLM_API_KEY=sk-ant-xxx
export ZA_LLM_API_BASE=https://api.anthropic.com
export ZA_LLM_MODEL=claude-sonnet-4-6
export ZA_MAX_TURNS=80
export ZA_WORKSPACE_DIR=./workspace
export ZA_LANG=auto
```

或创建项目根目录的 YAML 配置文件 `config.yaml`:

```yaml
default_backend: default
max_turns: 80
workspace_dir: ./workspace
memory_dir: ./memory
sessions_dir: ./workspace/sessions
language: auto

llm_backends:
  default:
    provider: anthropic
    api_key: sk-ant-xxx
    api_base: https://api.anthropic.com
    model: claude-sonnet-4-6
```

`config.yaml` 可以同时包含 `llm_backends` 和可选的 `bots:` 配置。机器人配置也可以单独放在 `ZA_BOT_CONFIG_PATH` 指定的 YAML 或 JSON 文件中；相对路径以项目根目录为基准。环境变量始终覆盖文件中的机器人字段。

每个渠道都必须在 `bots.<channel>_allowed_users`（或对应环境变量）中至少配置一个平台用户 ID；空列表表示「谁都不许」而不是「所有人」。确需公开时显式写 `"*"`；环境变量形式用逗号分隔（例如 `TG_ALLOWED_USERS=1001,1002`）。微信群聊、Discord guild、QQ 群、钉钉群、企业微信群默认不响应，需设置 `ZA_ALLOW_GROUP_CHATS=1` 开启。微信 bot token 仍保存在 `~/.wxbot/token.json`，`wechat_allowed_users` 只控制访问。

前端“渠道配置”弹窗只显示字段是否已配置，不会回显已有的 token、secret 等敏感值。可编辑字段留空会保留原值；由环境变量管理的字段不能在弹窗中修改。


多后端示例:

```yaml
default_backend: claude
failover_backends: [openai]

llm_backends:
  claude:
    provider: anthropic
    api_key: sk-ant-xxx
    api_base: https://api.anthropic.com
    model: claude-sonnet-4-6
  openai:
    provider: openai
    api_key: sk-xxx
    api_base: https://api.openai.com/v1
    model: gpt-4o
```

> 不要把真实 API Key 提交到 Git。`config.yaml` 已加入 `.gitignore`，默认作为本机项目配置使用。

## 快速开始

交互式 REPL:

```bash
zero-agent
```

一次性任务:

```bash
zero-agent -i "列出当前目录下的文件"
```

指定模型、工作目录和最大轮次:

```bash
zero-agent \
  -m claude-sonnet-4-6 \
  --workspace ./workspace \
  --max-turns 50 \
  -i "帮我分析这个项目的结构"
```

文件 I/O 批处理模式优先读取 `IODIR/input.txt`（兼容回退到 `input.md`），将首轮结果写入 `output.txt`，并保留兼容副本 `output.md`；后续轮次写入 `output1.txt`、`output2.txt` 等，每轮末尾包含 `[ROUND END]`。若存在 `reply.txt`，会继续处理下一轮；不会生成 `log.jsonl`:

```bash
mkdir -p tasks/demo
printf "总结 README.md 的内容" > tasks/demo/input.txt
zero-agent --task tasks/demo
```

Reflect 模式:

```bash
zero-agent --reflect path/to/reflect_module.py
```

Web UI:

```bash
pip install -e ".[ui]"
python -m zero_agent.frontends.desktop_bridge
```

This starts the same Web2 frontend used by the Tauri desktop app and opens it
in your browser at `http://127.0.0.1:14168/`.

pywebview 桌面窗口:

```bash
zero-agent-launcher
```

Tauri 桌面 Web bridge:

```bash
python -m zero_agent.frontends.desktop_bridge
```

The Web UI and Tauri desktop app use the same static frontend under
`zero_agent/frontends/desktop/static`.

渠道控制设置：

- 在桌面 Web UI 顶部打开“渠道设置”，可查看微信、企业微信、钉钉、QQ、飞书、Telegram、Discord 的配置和运行状态。
- 打开渠道的“配置”弹窗可编辑文件管理的字段；环境变量管理的字段会标记为不可编辑，已有敏感值不会显示。
- 微信使用“扫码登录”生成二维码；登录成功后凭据保存到 `~/.wxbot/token.json`，不会自动启动进程，必须再点击“运行”。
- “运行”控制对应渠道进程的启动与停止；未配置必要凭据的渠道不能启动。
- “连接 App”仅控制本地是否把新的入站消息交给 ZeroAgent；关闭时保留渠道进程，但不会处理新消息，已有任务不会被取消。
- 连接状态保存到 `temp/channel_settings.json`（可用 `ZA_CHANNEL_SETTINGS_PATH` 覆盖）；缺失或损坏的状态文件默认保持连接，兼容已有安装。

## 打包桌面 App

桌面 App 使用 Tauri 2 打包，前端静态资源位于
`zero_agent/frontends/desktop/static`，后端 bridge 仍使用当前 Python 环境运行。
打包前需要准备:

- Python 环境已安装 UI 依赖：`pip install -e ".[ui]"`
- 已安装 Node.js / npm
- 已安装 Rust toolchain 和 Tauri 对应平台依赖

macOS 上推荐使用仓库脚本完成构建、安装和启动验证:

```bash
./scripts/install.sh
```

该脚本会停止已运行的 ZeroAgent desktop/bridge 进程，重新安装 editable
Python 包，执行 Tauri release build，安装最新 DMG 到
`/Applications/ZeroAgent.app`，然后启动并检查
`http://127.0.0.1:14168/status`。

只打包不安装/不启动:

```bash
./scripts/install.sh --skip-install --no-start
```

手动打包:

```bash
pip install -e ".[ui]"
cd zero_agent/frontends/desktop
npm ci
npm run tauri -- build
```

构建产物位置:

- macOS DMG: `zero_agent/frontends/desktop/src-tauri/target/release/bundle/dmg/`
- Windows NSIS installer: `zero_agent/frontends/desktop/src-tauri/target/release/bundle/nsis/`

首次启动时，桌面 App 会读取 `~/.zero_agent_desktop_settings.json`
中的 `python_path` 和 `project_dir` 来启动 Python bridge。`scripts/install.sh`
会自动写入该文件；如果手动打包后看到 Setup 窗口，按提示选择当前项目目录和
Python 解释器即可。

## REPL 命令

| 命令 | 说明 |
| --- | --- |
| `/help` | 显示帮助 |
| `/tools` | 列出可用工具 |
| `/model` | 显示当前模型 |
| `/backends` | 列出可用 LLM 后端 |
| `/switch <name>` | 切换到指定后端 |
| `/session.<k>=<v>` | 动态设置当前 session 属性 |
| `/resume` | 生成恢复历史会话的提示 |
| `/continue` | 保存当前会话快照 |
| `/new` | 开始新会话 |
| `/plan <task>` | 创建并运行一个可验证的计划流程；验证完成后等待明确 `/plan execute`，不会自动改代码 |
| `/exit` | 退出 |

## 项目结构

```text
zero_agent/
  core/        # Agent 编排、配置、handler、loop、异常和类型
  llm/         # LiteLLM session、failover、factory、SSE parser、格式转换
  tools/       # 工具注册表；默认核心工具和可选工具模块
  extensions/  # 扩展运行时：插件 / skill 索引 / MCP，含三类事件语义
  memory/      # 记忆管理与 L4 会话压缩
  reflect/     # 反射式运行、目标模式、调度、subagent/team worker
  frontends/   # Web2/Tauri desktop bridge、静态前端和 launcher
  runners/     # CLI 入口
  utils/       # 配置向导、文件、文本、keychain、统计工具和 agent 辅助脚本
  plugins/     # Langfuse tracing 等插件
tests/         # pytest 测试
docs/          # quickstart、architecture、reflect 文档
```

## 文档

- [Quick Start](docs/quickstart.md)
- [Architecture](docs/architecture.md)
- [Extension Design](docs/extension-design.md)
- [Reflect](docs/reflect.md)
- [Memory evaluation](docs/memory-evaluation.md)
- [Contributing](CONTRIBUTING.md)

## 开发

```bash
pip install -e ".[all-extras,test]"
pytest tests/ -v
```

本仓库包含 GitHub Actions workflow，会在 push 和 pull request 时使用 Python 3.11、3.12 运行 pytest。`test` extra 提供 pytest 和 pytest-asyncio；`ui` extra 提供 Streamlit、FastAPI、Pillow 等 UI 测试依赖。

编码约定:

- Python 公共 API 使用 Google 风格 docstring（Args/Returns/Raises/Yields 按需出现）。
- 所有公开函数参数和返回值使用类型标注。
- 优先使用 dataclass 和依赖注入，避免模块级全局状态。
- 异常遵循 `ZeroAgentError -> ConfigError / LLMError / ToolError` 层次。
- 新功能需要补充或更新 `tests/` 中的测试。

## Langfuse tracing

Langfuse tracing is configured from the `langfuse` section in the project-local
`config.yaml`:

```yaml
langfuse:
  public_key: pk-lf-...
  secret_key: sk-lf-...
  host: https://us.cloud.langfuse.com
```

Install the optional dependency when tracing is needed:

```bash
pip install -e ".[monitoring]"
```

ZeroAgent creates one Langfuse client per Agent and traces every concrete
LiteLLM call, including streaming, non-streaming, Vision, failover, and error
paths. The active `config.yaml` is ignored by Git; do not commit real
credentials.

When `langfuse` is missing or the YAML section is absent/incomplete, tracing is
a no-op and Agent execution continues normally. For direct plugin callers that
do not provide an `AgentConfig`, the compatibility fallback reads:

```bash
export LANGFUSE_PUBLIC_KEY=pk-xxx
export LANGFUSE_SECRET_KEY=sk-xxx
export LANGFUSE_HOST=https://us.cloud.langfuse.com
```

### Langfuse MCP for Codex

The project-scoped Codex configuration in `.codex/config.toml` connects to the
official US Langfuse data MCP. Its local header helper reads the existing
project-scoped credentials from the ignored `config.yaml` (or falls back to
`LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` environment variables) and
generates the Basic Auth header at runtime. Credentials are not stored in the
tracked MCP configuration.

Only read tools for observations, metrics, scores, prompts, datasets, and
experiments are enabled. Trust this repository in Codex and restart the Codex
session for the project MCP configuration to load. This configuration makes
Langfuse tools available to Codex while working in this repository; it does not
add MCP client support to ZeroAgent's own ACP/runtime.

See the [official Langfuse MCP setup](https://langfuse.com/docs/api-and-data-platform/features/mcp-server).

## License

MIT. See [LICENSE](LICENSE).
