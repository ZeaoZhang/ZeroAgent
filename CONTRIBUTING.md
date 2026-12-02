# Contributing to ZeroAgent

感谢贡献！请遵循以下流程和规范。

## 开发环境搭建

```bash
git clone <repo-url> && cd ZeroAgent
pip install -e ".[all-extras]"
pip install pytest
```

运行测试确认环境正常:

```bash
pytest tests/ -v
```

## PR 流程

1. Fork 仓库并创建 feature 分支
2. 编写代码，遵循编码规范
3. 为新功能添加测试（`tests/` 目录下对应文件）
4. 运行 `pytest tests/ -v` 确保全部通过
5. 提交 PR，描述清楚做了什么和为什么

## 编码规范

- **注释**: Python 公共 API 使用 Google 风格 docstring（Args/Returns/Raises/Yields 按需出现）
- **类型标注**: 所有函数参数和返回值
- **类设计**: dataclass 优先，依赖注入优先
- **异常**: 使用 ZeroAgentError → ConfigError / LLMError / ToolError 层次
- **命名**: 函数 snake_case，类 PascalCase，私有 _prefix，常量 UPPER_SNAKE_CASE

## 测试

- 每个模块对应 `tests/` 下的一个测试文件
- 使用 pytest + fixtures
- Mock 外部依赖（LLM API、文件系统等）
- 目标: >80% 行覆盖率

## 工具边界

`ToolRegistry.with_builtins()` 的默认注册范围必须保持为 15 个核心原子工具:
`complete_task`、`code_run`、`file_read`、`file_write`、`file_patch`、`find`、`read_doc`、`fetch`、`web_search`、`update_working_checkpoint`、`start_long_term_update`、`ask_user`，
以及三个控制/画像工具 `enter_plan_mode`、`add_done_hook`、`memory_profile`（替代已移除的
`code_run(inline_eval=True)` 与直接改 `_done_hooks`）；新增或删除默认工具必须同时更新本节与
`tests/test_registry.py`。

`web_*` 浏览器工具由可选能力扩展 [`browser_tools/`](zero_agent/extensions/builtin/browser_tools/) 实现和注册，受 `extensions.browser` 控制，不要重新放回 `with_builtins()`。`search_web`、`vision`、`memory_plot`、`send_im` 属于 ZeroAgent 可选/实验性扩展模块。

## 项目结构

```
zero_agent/
  core/        — 编排层: exceptions, types, config, handler, loop, agent
  llm/         — LLM 后端: base, sessions, failover, factory, converters, sse_parsers
  tools/       — 工具系统: registry, builtin/(code, file, memory, user, utility) 默认核心; browser_tools/vision/im/search/memory_plot 可选扩展
  memory/      — 记忆管理: manager, compress_session
  reflect/     — 反射式唤醒: runner, autonomous, goal_mode, scheduler, agent_team_worker
  browser/     — 浏览器自动化 runtime
  frontends/   — Web2/Tauri desktop bridge、静态前端和 launcher
  runners/     — 运行器: cli
  utils/       — 工具函数和 agent 辅助脚本: configure, files, text, memory_stats, keychain
  plugins/     — 可插拔扩展: langfuse_tracing
tests/         — 测试
```
