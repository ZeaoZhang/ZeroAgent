# Reflect 系统使用指南

Reflect 系统提供反射式自动任务唤醒能力。运行时周期性检查触发条件，
满足条件时将任务注入 agent 执行。

## 快速开始

```bash
# 空闲自主模式: 用户离开 30 分钟后自动执行任务
zero-agent --reflect zero_agent/reflect/autonomous.py

# Goal 模式: 预算驱动的持续自改进
GOAL_STATE=/path/to/goal_state.json zero-agent --reflect zero_agent/reflect/goal_mode.py

# 定时任务: cron-like 调度
zero-agent --reflect zero_agent/reflect/scheduler.py

# BBS 协作: 从 BBS 接任务
zero-agent --reflect zero_agent/reflect/agent_team_worker.py
```

## Reflect 模块协议

每个模块需要导出以下属性:

| 名称 | 类型 | 必须 | 说明 |
|------|------|------|------|
| `INTERVAL` | `int` | 是 | check() 调用间隔(秒) |
| `check()` | `() -> str\|None` | 是 | 返回 task / None(休眠) / '/exit'(退出) |
| `ONCE` | `bool` | 否 | True 时触发一次后退出 |
| `init(dict)` | 否 | 初始化回调，传入配置字典 |
| `on_done(result)` | 否 | 任务完成后回调 |

## 内置模块

### autonomous.py — 空闲检测

`INTERVAL = 1800` (30 分钟)。用户离开超时后返回自主任务 prompt。

### goal_mode.py — 目标驱动

`INTERVAL = 3`。从 JSON state 文件读取目标和预算配置，
在预算耗尽前持续唤醒 agent 推进工作，预算耗尽时自动收口。

State JSON 格式:
```json
{
  "objective": "实现 XXX 功能",
  "budget_seconds": 3600,
  "max_turns": 50,
  "done_prompt": "收口完成后将报告发送给 xxx"
}
```

环境变量: `GOAL_STATE` 指定 state 文件路径。

### scheduler.py — 定时任务

`INTERVAL = 120`。默认扫描项目根目录下 `./sche_tasks/` 的 JSON 任务文件，
也可通过 `ZA_SCHED_TASKS_DIR` 指定可写运行目录。按 schedule 时间触发。
支持 repeat: `once/daily/weekday/weekly/monthly/every_Nh/every_Nm`。
任务必须显式写 `"enabled": true` 才会被调度；缺省 `enabled` 视为关闭
（CLI 与桌面面板使用同一默认值，避免意外启动历史遗留任务）。

任务 JSON 格式:
```json
{
  "enabled": true,
  "repeat": "daily",
  "schedule": "09:00",
  "prompt": "每日站会纪要...",
  "project_id": "可选-任务所属项目",
  "task_kind": "可选-任务类型"
}
```

每次触发都会在 `.state.json` 里分配一个持久的 `run_id` 和独立的
checkpoint session id，并把绝对报告路径作为 `expected_artifacts` 传给
`ZeroAgent.run()`。因此：

- 任务等待人工答复（`WAITING`）时不会被定时器重试，也不会被后续无关任务覆盖检查点。
- 用 `/scheduler reply <wait-id> <answer>` 恢复指定问题，或用 `/scheduler reply <run-id> <answer>` 回答该次运行当前的问题。`/scheduler waiting` 列出两个标识。重复提交不会再次执行，已结束问题的 `wait-id` 会被拒绝。
- 进程重启后，旧的 `running` 条目会按崩溃恢复（记录 `last_error`、保留 `attempts` 并进入退避重试），等待中的任务继续等待自己的回复。
- 审批类等待仍使用原有审批语义，回复只作为待答任务的用户输入，不会被调度器自动批准。

#### 运行预算与报告投递

`/scheduler` 显示每个任务最近一次的执行、报告验证和投递状态；
`/scheduler runs` 查看近期运行和仍待核对的投递，`/scheduler runs <任务名>` 按任务筛选。
任务名是 JSON 文件名去掉 `.json`。执行成功不代表文件已经送达。

可选字段 `budget_seconds` 限制每次运行的执行时间。等待用户答复不计时，
恢复后只使用剩余时间。取消或耗尽预算不会触发本次任务的失败重试。
中止采用协作方式，正在进行的外部操作可能要等到调用返回才结束。

默认只在本地保存报告。需要主动投递时，在**调度器进程**的环境中配置目标别名，
并在任务 JSON 中显式选择 `send`。例如（请替换为自己的 ID）：

```bash
export ZA_SCHED_DELIVERY_TARGETS='{"owner":{"channel":"telegram","account_id":"123456","chat_id":"789012"}}'
```

```json
{
  "enabled": true,
  "repeat": "weekday",
  "schedule": "09:00",
  "prompt": "整理今天的待办，只生成报告，不自行发送。",
  "budget_seconds": 600,
  "delivery": {"mode": "send", "target": "owner"}
}
```

使用现有渠道凭据。渠道须处于连接状态，收件人须显式列入对应的允许名单，
仅配置 `*` 不够。不要把令牌、密钥或任意 URL 写入投递目标。

| channel | account_id | chat_id（仅私聊） |
| --- | --- | --- |
| `telegram` | Bot 的数字 ID | 已主动联系 Bot 的用户 ID |
| `feishu` | 应用 ID（`cli_…`） | 同应用的用户 Open ID（`ou_…`） |
| `discord` | Bot 用户 ID | 接收者用户 ID，不是频道 ID |

- 只投递本次验证过、发送时仍匹配摘要的 Markdown 报告，最大 8 MiB。停用任务、撤销授权、更换目标或文件变更会阻止补发。`draft` 只禁止调度器自动投递，不约束任务自身调用其他外部工具。
- 平台明确未接收的暂时性错误会在 2、4、8 分钟后随调度检查重试，最多尝试四次，不重新执行模型。`sent` 表示平台确认或人工核实，不代表用户已读。
- `unknown` 表示发送中断或回执不确定。先核对目标会话，再从 `/scheduler runs` 复制尝试编号和运行 ID。已收到时运行 `/scheduler resolve <attempt> <run_id> sent`。只有确定未收到时才运行 `/scheduler resolve <attempt> <run_id> unsent`。调度器会忽略已经过期的确认，重复提交也不会重复授权。

### agent_team_worker.py — BBS 协作

`INTERVAL = 60`。轮询 BBS API 获取新帖，有新任务时返回协作 prompt。

配置: `agent_team_setting.json` 在 reflect 模块同目录下。

## 自定义模块

创建一个 Python 文件:

```python
INTERVAL = 300  # 5 分钟检查一次

def check():
    if some_condition():
        return "执行某个任务"
    return None

def on_done(result):
    print(f"任务完成: {result}")
```

运行: `zero-agent --reflect /path/to/my_reflect.py`
