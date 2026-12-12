# ZeroAgent

ZeroAgent 是一个基于 `litellm` 的可复用自主 Agent 框架，采用 generator-based agent loop 的核心交互模式，同时把 LLM 后端、工具系统、记忆、插件、CLI 和反射式运行拆成可测试的模块。

## 特性

- **Generator-based Agent Loop**: LLM 调用和工具执行以 Python generator 流式产出状态，最终返回结构化结果。
- **多后端与容错**: 支持多个 LLM backend、运行时切换、failover 和 spring-back。
- **工具注册表**: `ToolRegistry.with_builtins()` 注册核心工具，并支持自定义工具注册。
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

macOS / Linux 运行 `python scripts/install.py` 安装独立环境（Python 3.11–3.13、Bash、GNU gettext）。依次运行 `~/.local/bin/zero-agent onboard`、`~/.local/bin/zero-agent doctor` 和 `~/.local/bin/zero-agent start --open`。默认使用 `~/.zeroagent/config.yaml`。详见 [快速开始](docs/quickstart.md)。

开发者也可以安装源码：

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

`ToolRegistry.with_builtins()` 提供以下核心工具：

- `complete_task`
- `declare_outputs`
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
- `enter_plan_mode`
- `add_done_hook`
- `session_history`
- `memory_profile`

浏览器工具（`web_scan` / `web_execute_js` / `web_screenshot` / `web_tabs` / `web_cdp` / `web_input` / `web_network` / `web_intercept` / `web_wait` / `upload` / `download`）由可选能力扩展 [`browser_tools/`](zero_agent/extensions/builtin/browser_tools/) 加载，不再默认注册。`extensions.browser: auto`（默认）只在 `[browser]` runtime 可导入时注册。`true` 强制启用，`false` 关闭。

`search_web`、`vision`、`memory_plot`、`send_im` 是 ZeroAgent 的可选/实验性扩展模块，不会默认注册进 `with_builtins()`。用户上传的图片会以路径引用写入历史，并在 `vision: true` 的当前 backend 请求时展开为原生图片块；工具生成的截图/验证码也会在下一轮自动作为原生图片发送。`vision` 工具只在当前模型不支持视觉时才出现在工具列表里，用于读取图片路径。

### 自定义工具与任务证据

通过 `ToolRegistry.register(ToolDefinition(...))` 注册的工具，如果其成功结果需要被 `complete_task.evidence_refs` 引用，必须声明合法的 `evidence_kind`（`read`、`write`、`execute`、`web` 或 `verify`）。声明为上述类型的工具，handler 正常返回的普通字符串/字典会记录为 `success`；结果字典显式返回 `status=error` 或 `status=interrupt` 时记录为失败。未声明证据类型的自定义工具会保守地保持任务为 `OPEN`，不会将任务推进到要求证据引用的 `EXECUTING` 状态；`memory`、`user` 和 `system` 类型也不会触发该推进。

### 要求交付文件

```bash
zero-agent -i '用本周素材生成 A 项目周报草稿' \
  --project-id A --task-kind weekly_report --output-file reports/week-2.md
```

`--output-file` 可重复指定，相对路径以工作区为基准。Python 调用使用 `ZeroAgent.run(..., expected_artifacts=("reports/week-2.md",), project_id="A", task_kind="weekly_report")`。交互中由助手选择文件名时，先调用 `declare_outputs(paths=[...])` 再写文件。调用工具只能追加交付要求。

`complete_task` 必须引用生成了目标文件新内容的成功工具记录。运行时检查文件仍然可读、非空且内容摘要符合记录。Markdown、纯文本和 CSV 还须包含有效的 UTF-8 非空白文本，JSON 必须能解析。验证过的路径通过 `terminal.certificate.verified_artifacts` 返回。会话等待和重启保留同一份契约及证据。

### 本机管理与任务中心

Web2 顶部「任务中心」可查询运行记录、核对不确定的投递、查看与撤销记忆更改、预览整理、启停技能、查看 MCP 配置和本机诊断。打开面板不会主动连接外部 MCP 服务。

```bash
zero-agent doctor --json               # 只读诊断；错误时返回非零
zero-agent start --port 14168 --open   # 打开带授权的本地页面，勿分享链接
zero-agent status
zero-agent logs -n 30
zero-agent restart
zero-agent stop
zero-agent backup create ./data.zip
zero-agent restore ./data.zip          # 默认仅预览，确认后加 --apply
zero-agent update                      # 查看托管安装版本
zero-agent update --version X.Y.Z --dry-run
zero-agent update --rollback X.Y.Z --dry-run
```

备份和恢复前请停止服务、渠道和调度器。ZIP 未加密，可能含私人对话和记忆，默认不含配置密钥。只恢复可信来源；`--include-secrets` 需明确选择。恢复预览列出数据位置，保留现有审批设置，并检查保留的调度任务与备份账本是否冲突。跨目录恢复时，默认工作区中的会话会随工作区迁移，使用自定义工作目录的会话会提示核对路径。`update` 仅管理独立安装环境，去掉 `--dry-run` 才执行切换。版本回滚不代替数据恢复。

若托管安装的旧启动器未随升级更新，可运行 `zero-agent update --repair-launcher --dry-run` 预览，然后去掉 `--dry-run` 执行。命令只替换可识别的旧版托管启动器。

### 技能和 MCP

```bash
zero-agent skills package ./report ./report.zip
zero-agent skills install ./report.zip
zero-agent skills list --json
zero-agent skills disable report
zero-agent skills enable report
zero-agent skills update report ./report
zero-agent skills remove report
zero-agent mcp list
zero-agent mcp check docs
```

技能目录包含 `SKILL.md`；可在 YAML 头声明 `version: "1.0.0"` 和 `requires_zeroagent: ">=0.2.0,<1.0"`。Python 插件可用同样的字段：单文件 `demo.py` 对应 `demo.plugin.json`，目录插件使用目录内的 `plugin.json`。请只安装信任的内容。

在扩展目录的 `mcp.json` 中配置本地 `command` 或远程 `url`。下例仅向模型开放 `lookup`，地址和工具名应替换为已授权服务的实际值：

```json
{
  "mcpServers": {
    "docs": {
      "url": "https://tools.example.org/mcp",
      "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"},
      "enabledTools": ["lookup"],
      "toolPolicies": {"lookup": {"effects": ["read"]}},
      "timeout": 15
    }
  }
}
```

也可以用 `oauth` 对象替换 `headers`，提供 `clientId`、`authorizationEndpoint`、`tokenEndpoint` 和空格分隔的 `scope`。使用 `zero-agent mcp login docs` 授权，`zero-agent mcp logout docs` 清除本地授权。`check` 会连接远程服务；对 stdio 仅检查可执行文件，不启动子进程。详见 [扩展说明](docs/extension-design.md)。

### 跨周偏好与后台任务

在桌面「用户画像」里，选择「项目 + 任务类型」，填入项目 `A`、任务类型 `weekly_report`、规则 `weekly_report.group_by` 和值 `risk`。同一个键可以设置全局默认值。撤回项目例外后，下一次任务使用匹配的默认值；助手也可以用 `memory_profile(action="withdraw", scope="project_task", keep=["weekly_report.delivery"])` 一次撤回该例外中的整组规则，只保留明确要继续生效的规则。旧版 `user_profile.md` 继续作为自由文本备注，规则及修订号位于 `memory_dir/preferences.db`。两个窗口同时修改同一条记录时，后保存的窗口会收到冲突提示。

定时任务 JSON 可指定 `project_id` 与 `task_kind`。`/scheduler` 显示待答项。用 `/scheduler reply <wait_id> <答复>` 回答指定问题，或用 `/scheduler reply <run_id> <答复>` 回答该次运行当前的问题。重启后继续使用相同标识。详见 [Reflect 使用指南](docs/reflect.md)。

```bash
zero-agent memory history --limit 10
zero-agent memory organize --dry-run
zero-agent memory organize --apply
zero-agent memory undo CHANGE_ID
zero-agent improve --offline --json
```

撤销会检查当前版本；发生冲突时不会覆盖后来的编辑。整理只处理可安全辨认的重复项，不依靠模型猜测事实。离线评测不调用付费模型，也不能替代候选发布所需的独立回放验证。

使用真实模型回放合成周报，在独立目录保存交付物和对照报告：

```bash
python -m zero_agent.evaluation.personal_work --config config.yaml \
  --workspace /tmp/za-weekly-eval --arm both --no-deliver \
  --json-out /tmp/za-weekly-eval/result.json
```

回放会产生模型调用费用。`--list` 仅列出场景。选择 `--rubric judge --judge-backend NAME` 可启用独立裁判。

### 验证并发布候选变更

```bash
python -m zero_agent.release propose --kind sop --name weekly_report --source ./weekly_report.md
python -m zero_agent.release show <候选编号>
python -m zero_agent.release verify <候选编号> --replay-config /path/to/eval-model.yaml
python -m zero_agent.release release <候选编号> --replay-config /path/to/eval-model.yaml
python -m zero_agent.release rollback <候选编号>
```

`propose` 保存候选内容与当前版本的哈希，`release` 核对回放和基础版本。`rollback` 使用发布前备份；目标文件在发布后又被编辑时会提示冲突，以保留这些编辑。

`--replay-config` 指向专供候选验证使用的模型配置，包含 `default_backend` 与 `llm_backends`。候选 Python 在系统沙箱内运行。建议为它配置本地模型接口或单独的评测凭据。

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

渠道会话：

- 私聊按平台、机器人账号和对话区分；群聊按群共享，Telegram 论坛话题分别保存。没有稳定机器人标识时，设置 `ZA_<渠道大写名>_ACCOUNT_ID`，例如 `ZA_WECHAT_ACCOUNT_ID`。更换机器人时请更换别名，勿填令牌。
- 群内仅任务发起人或指定管理员能停止任务。用 `ZA_<渠道大写名>_ADMINS` 指定管理员 ID（逗号分隔，仍需在准入名单中）；仅管理员能切换群模型、重置或恢复群会话。`/stop` 只停止当前执行；`/cancel` 取消本人的待答或撤回本人排队的请求。
- `/status` 查看待答编号；发起人使用 `/reply <wait_id> <答复>` 恢复，普通消息不会作为审批。重启后未确认执行结果的任务不会自动重跑，先核对结果再决定是否重发。
- `/new` 归档空闲会话并开启新对话；`/restore` 恢复本对话最近的历史，`/continue` 列出可选历史，`/continue <id>` 恢复指定历史。只恢复对话和模型，不复用旧按钮、文件或未完成任务。旧版未标明归属的进程日志不对机器人开放。
- 渠道使用独立工作区，不再共享本机画像、文件、浏览器、任意代码执行和外部插件。私聊可读写本会话文件，群聊只读。桌面与 CLI 的工具配置不受影响。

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

## Langfuse 追踪

在项目根目录的 `config.yaml` 中填写 `langfuse` 段即可开启：

```yaml
langfuse:
  public_key: pk-lf-...
  secret_key: sk-lf-...
  host: https://us.cloud.langfuse.com
```

需要先安装可选依赖：

```bash
pip install -e ".[monitoring]"
```

每个 Agent 创建一个 Langfuse client，追踪每一次实际的 LiteLLM 调用，覆盖流式、非流式、
视觉、failover 与异常路径。`config.yaml` 已被 Git 忽略，不要把真实凭据提交进版本库。

未安装 `langfuse`，或配置段缺失/不完整时，追踪降级为空操作，Agent 照常运行。直接调用插件、
手上没有 `AgentConfig` 的场景回退读取以下环境变量：

```bash
export LANGFUSE_PUBLIC_KEY=pk-xxx
export LANGFUSE_SECRET_KEY=sk-xxx
export LANGFUSE_HOST=https://us.cloud.langfuse.com
```

## License

MIT. See [LICENSE](LICENSE).
