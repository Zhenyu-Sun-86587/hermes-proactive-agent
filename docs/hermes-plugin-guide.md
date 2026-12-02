# Hermes 插件开发指南（基于 `hermes-agent` 源码整理）

> 源码基线：`hermes-agent`
> 核心参考文档：
> - `hermes-agent/plugins/AGENTS.md`（插件架构原则、隔离边界、兼容契约）
> - `hermes-agent/website/docs/developer-guide/plugins/index.md`（官方插件完整开发手册）
> - `hermes-agent/website/docs/developer-guide/plugins/public-api.md`（允许导入的公开 API 白名单）
> - `hermes-agent/website/docs/developer-guide/plugin-llm-access.md`（`ctx.llm` / `ctx.side_question` / `ctx.fork_session`）

---

## 1. 核心铁律：Plugins Never Touch Core

1. **绝不修改 `hermes-agent` 核心代码**（`run_agent.py`、`cli.py`、`gateway/run.py`、`hermes_cli/main.py` 等）。插件必须活在自己的独立目录中，只通过 `PluginContext (ctx)`、公开 Hook 和公开 API 白名单工作。
2. **只导入公开 API**：`hermes plugins validate` 会校验 `hermes-agent/hermes_cli/data/plugin_api.json` 中的白名单（汇总见 `public-api.md`）。私有内部路径不要导入；`if TYPE_CHECKING:` 下的导入不计入。
3. **多 Profile 进程安全**：单个 Hermes 进程可同时服务多个 Profile。**严禁在 `register(ctx)` 阶段缓存 `HERMES_HOME` 或数据库连接为全局单例**，所有路径/存储/状态必须按调用时的活跃 Profile 解析（如 `ctx.profile_name`、`plugin_data_dir()`、`get_hermes_home()`）。

---

## 2. 插件目录结构与安装位置

用户插件放置在 `$HERMES_HOME/plugins/<plugin-name>/`（或项目级 `./.hermes/plugins/<plugin-name>/`）：

```text
<plugin-name>/
├── plugin.yaml        # 插件清单（Manifest v2，声明工具/Hook/配置/权限）
├── __init__.py        # 必须导出 register(ctx) 入口函数
├── schemas.py         # 工具 JSON Schema 定义
├── tools.py           # 工具实现
├── hooks.py           # Hook 回调实现
└── ...                # 业务模块（调度器、存储、RSS 等）
```

> **重要**：永远不要把运行时状态/数据库写进插件安装目录（`hermes plugins update/remove` 会覆盖或删除该目录）。持久化数据一律放 `$HERMES_HOME/plugin-data/<plugin-name>/`。

### `plugin.yaml`（Manifest v2 推荐模板）

```yaml
name: proactive-agent
version: 0.1.0
manifest_version: 2
api_version: 1
description: Personal Agent Proactivity System (V0.5)
provides_tools:
  - proactive_status
  - proactive_manage
  - proactive_schedule_wakeup
provides_hooks:
  - pre_llm_call
  - post_llm_call
  - post_tool_call
  - post_api_request
capabilities:
  - gateway.platform_actions  # 仅在确实需要平台动作时声明；未声明则 fail-closed
config_schema:
  role:
    type: str
    choices: [user, autonomous]
    default: user
    description: "Profile A (user) or Profile B (autonomous)"
  peer_profile:
    type: str
    default: ""
    description: "Paired profile name (e.g. Profile A name for Profile B)"
  enabled:
    type: bool
    default: true
    description: "Master switch for proactive scheduling"
```

* `provides_tools` 必须与 `register(ctx)` 实际注册的工具完全一致，否则 `hermes plugins validate` 失败。
* `config_schema` 会自动生成 Desktop 设置表单和 `hermes plugins config <name>` 交互编辑，配置写入 `plugins.entries.<id>.settings`。

---

## 3. `PluginContext (ctx)` 核心能力速查

源码位于 `hermes-agent/hermes_cli/plugins_context.py`，在 `__init__.py` 的 `def register(ctx):` 中接收：

### 3.1 工具、命令与 CLI 子命令
* **注册 LLM 工具**：
  ```python
  ctx.register_tool(
      name="proactive_manage",
      toolset="proactive",
      schema=TOOL_SCHEMA,   # OpenAI function tool schema dict
      handler=handler_fn,   # (args: dict, **kwargs) -> str (JSON string)
  )
  ```
* **注册会话内斜杠命令**（CLI / TUI / Telegram / Discord 通用，0 Token 确定性执行）：
  ```python
  def _cmd(raw_args: str, *, session_id: str = "", platform: str = "", source=None) -> str:
      ...
  ctx.register_command(
      name="proactive",
      handler=_cmd,
      description="Control proactive agent",
      args_hint="[status|pause|resume|cancel <id>]",
      busy_policy="dispatch",  # 允许在会话执行中立即响应
  )
  ```
  * 注意：斜杠命令运行在 Gateway 进程中，返回字符串给用户，**不要用 `print()`**。
* **注册终端 CLI 子命令**（`hermes proactive <subcmd>`）：
  ```python
  ctx.register_cli_command(
      name="proactive",
      help="Proactive agent scheduler and management",
      setup_fn=setup_argparse,
      handler_fn=run_cli,
  )
  ```

### 3.2 Hook 体系（必须接受 `**kwargs`）
```python
ctx.register_hook("pre_llm_call", on_pre_llm_call)
```
常用 Hook（完整列表见 `website/docs/developer-guide/plugins/index.md#hook-fire-sites`）：
* `pre_llm_call(session_id, user_message, conversation_history, is_first_turn, model, platform, **kwargs)`
  * 返回 `{"context": "..."}` 或纯字符串 → **临时追加到当前轮用户消息末尾**（不改 System Prompt，保留 Prompt Cache，不污染历史库）；默认上限 10,000 字符。
  * 返回 `{"action": "block", "message": "..."}` → 0 Token 拦截本轮。
  * 返回 `None` → 仅观察。
* `post_llm_call(session_id, user_message, assistant_response, conversation_history, model, platform, side_question_token, review_signals, **kwargs)`
* `pre_tool_call(tool_name, args, task_id, **kwargs)` → 可返回 `{"action": "block", "message": "..."}` 硬拦越权工具。
* `post_tool_call(tool_name, args, result, task_id, duration_ms, **kwargs)` → 记账硬事实。
* `post_api_request(..., usage, api_duration, finish_reason, **kwargs)` → 真实 Token/费用记账（每次原始 API 调用触发）。
* `pre_auxiliary_call` / `post_auxiliary_call` → 辅助模型调用记账。
* `on_session_start` / `on_session_end` / `on_session_reset`。

### 3.3 配置、状态与持久化存储
* **插件配置**（`config.yaml` 中 `plugins.entries.<id>.settings`）：
  ```python
  val = ctx.get_config("role", default="user")
  ctx.set_config("enabled", False)
  ```
* **轻量运行时状态**（每 Profile 隔离，原子写，上限 10 MiB）：
  ```python
  ctx.state.get("last_report_at", default=None)
  ctx.state.set("last_report_at", iso_ts)
  ```
* **持久化目录与 SQLite（强烈推荐用于本项目的事项/压力/日志表）**：
  ```python
  from plugins.plugin_storage import plugin_data_dir, plugin_db

  data_dir = plugin_data_dir("proactive-agent")  # <HERMES_HOME>/plugin-data/proactive-agent/
  conn = plugin_db("proactive-agent")            # <data_dir>/data.db (WAL 模式, foreign_keys=True)
  ```
  * 双 Profile 共享同一份状态库时，建议显式指向统一数据目录（例如通过配置 `shared_data_dir` 或 root home 下的 `plugin-data/proactive-agent/`，并用 SQLite WAL 保证读写安全）。

### 3.4 只读读取 Profile A 近期对话（重要：`hermes_state` 已废弃！）
不要使用已废弃的 `hermes_state.SessionDB`！请使用新的 `persistence` 公开接口（支持无锁、不创建不迁移的纯只读打开）：

```python
from pathlib import Path
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence_assembly import open_persistence_reader

with open_persistence_reader(Path(profile_a_home)) as store:
    sessions = store.sessions.list_sessions(SessionQuery(), SessionWindow(limit=5))
    for s in sessions:
        msgs = store.messages.read_transcript(s.session_id)
        # 按时间过滤最近 N 轮 user/assistant 纯文本，剥离 tool output
```
* 发送前如需脱敏，使用 `ctx.redact_text(text, force=True)` 或 `from agent.redact import redact_sensitive_text`。

### 3.5 LLM 调用、后台会话与定时任务
* **单次结构化/文本 LLM 调用**（适合低频内务轨总结、笔记压缩、汇报生成，复用宿主凭据与路由）：
  ```python
  ctx.register_auxiliary_task("housekeeping", display_name="Proactive Housekeeping", description="...")
  res = ctx.llm.complete(messages=[...], task="housekeeping", max_tokens=1500, purpose="proactive.housekeeping")
  # 或结构化输出:
  res = ctx.llm.complete_structured(instructions=..., input=[...], json_schema=..., task="housekeeping")
  # res.text / res.parsed / res.usage (input_tokens, output_tokens, total_tokens, cost_usd)
  ```
* **拉起完整多步自主会话（Profile B 前台执行轨）**：
  * 参考 `hermes-agent/plugins/kanban` 的官方模式：通过 `hermes -p <profile_b> chat -q "<prompt>"` 启动独立干净会话（天然隔离 Profile B 工具集与权限，每次新会话，不污染 Profile A），或结合 `cron.plugin_api.ensure_named_job(..., home=profile_b_home)`。
* **Hermes 原生定时 / 空闲任务**：
  * `from cron.plugin_api import ensure_named_job, delivery_platforms`
  * `ctx.register_idle_task(name, fn, interval_hours=..., min_idle_hours=...)`（实验性）
  * `ctx.current_cron_execution()`：判断当前是否处于 cron 触发中。
* **向会话投递消息**：
  * `ctx.post_message(text)` / `await ctx.apost_message(text)`
  * `ctx.inject_message(content, role="user", session_key=..., origin=...)`（需在目标 Profile 配置 `plugins.entries.<id>.allow_gateway_injection: true`）。

### 3.6 Profile 定位辅助
* `ctx.profile_name`：当前活跃 Profile 名（如 `"default"` 或 `"proactive-bg"`）。
* `from hermes_constants import get_hermes_home`：当前活跃 Profile 目录。
* `from hermes_cli.config_effective import load_root_config`：读取根 `$HERMES_HOME/config.yaml`。

---

## 4. 调试与验证命令

```bash
# 1. 静态校验插件 manifest、declared tools、私有 API 导入告警
hermes plugins validate /path/to/plugin

# 2. 调试插件发现与加载过程
HERMES_PLUGINS_DEBUG=1 hermes plugins list

# 3. 单元测试：使用临时 HERMES_HOME 走真实发现路径（参考 hermes-agent/tests/plugins/）
pytest tests/
```
