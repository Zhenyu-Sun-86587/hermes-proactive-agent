# proactive-agent V1

为 Hermes 增加无人提问时的主动研究。Profile A 接受交办、取消和暂停，Profile B 运行零 Token 调度器。获得预算后，前台会新建一个带只读工具的 Hermes 会话。低频内务轨用结构化模型调用整理笔记。需要周期汇报时，另一次调用只读取本期事件和待用户决定的长期责任，两次用量分别计入预算。原型在 Linux 和工作区内的 Hermes 源码版本 `90f5ed2c` 上验证。

## 安装与启动

下面使用默认用户 Profile A 和名为 `research` 的独立 Profile B。在包含 `proactive-agent/` 的目录执行。已创建 B 时可跳过第一行。使用自定义 Hermes 根目录时，将 `~/.hermes` 换成实际路径。

```bash
hermes profile create research
mkdir -p ~/.hermes/plugins ~/.hermes/profiles/research/plugins
ln -s "$PWD/proactive-agent" ~/.hermes/plugins/proactive-agent
ln -s "$PWD/proactive-agent" ~/.hermes/profiles/research/plugins/proactive-agent
hermes -p default plugins enable proactive-agent
hermes -p research plugins enable proactive-agent
hermes -p research proactive init-worker --peer default
hermes -p default proactive pair research
hermes -p default proactive configure --timezone Asia/Shanghai --quiet-start 22 --quiet-end 8
hermes -p research proactive run
```

先为 B 配置模型及 Web 搜索后端，再运行 `init-worker`。已有 B 升级插件或将内务模型切换到 DeepSeek 后，重新执行 `hermes -p research proactive init-worker --peer default`，为内务任务设置原生输出上限（默认 1500 tokens）。B 的 `init-worker` 保留现有模型设置，配置主动角色，关闭工具延迟加载、自动模型标题、后台记忆评审和上下文压缩，让本轮搜索、研究工具直接出现在模型的工具列表中。使用 Hermes 默认的进程内插件加载模式。如已运行 Gateway，请重载插件及配置。调度器是独立、可由进程管理器托管的前台进程，默认每 60 秒评估一次。单步调试可用 `hermes -p research proactive tick`。用系统定时器调用 `tick` 时，将 B 的插件设置 `tick_seconds` 设为实际调度间隔，供程序识别停机空窗。

配对后默认进入观察模式，研究仍会消耗 B 的模型预算。要启用实发，在 A 上把收件目标绑定为本人已有的私聊。下面的数字需替换为自己的 ID。每次重新配对都会回到观察模式。

```bash
hermes -p default proactive pair research --to telegram:123456789
hermes -p default proactive configure --delivery live
```

## 使用

以下命令可在 A 的本地会话或已绑定的私聊中执行。

```text
/proactive_agent assign 跟进 Hermes 发布 --keywords Hermes --rss-sources hermes-releases
/proactive_agent assign 周五复核实验结果 --deadline 2026-12-04T17:00:00+08:00
/proactive_agent status
/proactive_agent pause_item 1
/proactive_agent resume_item 1
/proactive_agent complete 1
/proactive_agent cancel 2
/proactive_agent source hacker-news off
/proactive_agent budget 100000 35000 8000
/proactive_agent stop
/proactive_agent pause
/proactive_agent resume
```

这些操作同样接受 `hermes -p default proactive …`。斜杠命令 `/proactive_agent` 可在当前轮运行时执行。Hermes 将 `/proactive` 保留为已退役命令。自然语言交办使用 A 的 `proactive_manage`，查询使用 `proactive_status`。预算命令三个参数依次是 24 小时周期总 Token 上限、单轮上限和留给内务及汇报的额度。

`stop` 中断当前运行，`pause` 同时停掉后续调度、RSS 和汇报。勿扰时段允许静默研究。实发前重新检查运行权限、勿扰和最近 24 小时发送次数（默认 3 条）。通过 `hermes -p <A> send` 投递到绑定私聊，成功时 Hermes 同步 assistant 消息到 A 的会话。若平台已收件而镜像失败，A 会在该私聊的下一轮补入一次上下文。被拒发送的正文不会排队。

## 压力与执行

| 环节 | V1 行为 |
| --- | --- |
| 连续压力 | 好奇、关怀和最多 5 个活跃事项分别保存 tonic、phasic 和退避。临期责任加速，自主探索基线趋近 65，刺激半衰期 3 小时。对话清空关怀，忙碌和高压责任抑制探索。 |
| 合并唤醒 | 按最高三项的 1、½、¼ 权重计算风险率，以实际时间间隔换算概率。单项满 100 或综合满 120 必醒。不应期默认 2 小时。到期预约及高优发布与压力理由合并。 |
| 输入与预约 | 内置 Hacker News RSS 和 Hermes Releases Atom。首批建立基线，后续按条目 ID 去重。显式关键词、标签、源名决定脉冲及共振。最多保留 8 个事项预约。 |
| 原生前台 | 启动 `hermes -p research chat --query-file - --oneshot -Q --toolsets web,session_search,proactive_worker --max-turns 8 --run-budget 300 --source tool`。时间预算单位为秒。每轮绑定新 session ID，读 A 的近期对话、责任清单、研究摘要和最多两条旧 Idea。 |
| 写回与泄压 | `proactive_work` 负责笔记、草稿、Ideas、预约、源开关及受控直发。会话以 `finish(labels)` 交差，程序处理归零、保留动量、减半并退避、转等待。未提交标签的异常会话对本轮触发项执行减半与退避。 |
| 低频内务 | 满周期或开放笔记超阈值时，按 JSON Schema 审阅兴趣、知识和失败记录。周期汇报覆盖上次成功汇报以来的日志，勿扰或投递失败保留原覆盖起点。 |

B 需要使用 Hermes 自己执行工具循环的模型路由。本地端点集成测试走 Chat Completions。由外部 agent 自行执行工具的后端绕过 Hermes 执行钩子，B 会拒绝这类路由。

前台通过原生工具集和 `pre_tool_call` 双重约束执行。主推理请求由 `llm_execution` 预扣输入及输出额度，`post_api_request` 收到实际用量后核销。进程中断或提供方未返回用量时保留预扣。成本取决于宿主是否返回价格。额外开启的 Hermes 辅助任务通过 `post_auxiliary_call` 接收账单，宿主只为这类调用提供观察钩子。基线运行请保持 `init-worker` 的 B 配置。

Chat Completions 首轮若按整包字节预扣会超出余额，插件仅对系统提示词和函数工具定义中的普通 ASCII 按约三字节一 token 估算。动态消息、工具结果、非 ASCII 和模板中的长连续字符串按 UTF-8 字节保留，另加 256 tokens 的协议余量。使用这条估算时先独占当轮可用余额，并在实际发出的请求上限制输出。估算依赖模型的分词方式，供应商仍可能返回超出预扣的账单。插件全额记账，立即结束该轮；缺回执时保留预扣。整个路径只用 Python 标准库。

同一轮次、模型路由、工具配置和消息前缀完全匹配时，后续请求复用实际输入回执，仅对新增消息按字节估算。使用 DeepSeek 官方 Anthropic Messages 路由时，若本地估算超过余额，可用官方 `count_tokens` 核对实际输入后再决定是否放行。模型提交 `finish` 后直接结束本轮收费调用。无未结预扣的正常预算熔断会使 `tick` 返回 0，并在结果中给出 `reason=budget`。

状态与 Markdown 格式研究笔记保存在 A 的 `plugin-data/proactive-agent/data.db`。兴趣与复核知识分别写入同目录的 `interests.md`、`knowledge.md`。完整活动回放可查询 `events`，原生前台会话保存在 B 的会话库中。

## 验证与对照

在工作区根目录使用已安装此版 Hermes 和 pytest 的 Python 环境运行验证。

```bash
PROACTIVE_TEST_CHAT=1 PYTHONPATH="$PWD/hermes-agent" python -m pytest -q proactive-agent/tests
hermes plugins validate ./proactive-agent
```

这版 Hermes 的加载器会提示忽略 `provides_commands` 和 `provides_middleware` 元数据。命令和中间件均由 `register(ctx)` 注册，校验器要求声明实际注册的中间件。

测试中的原生 B 会话使用临时 Profile 和回环 HTTP 模型服务。安装 Hermes 的 Telegram 扩展后，同一命令还会通过回环 Bot API 测试实际发送与 A 会话镜像。

固定间隔基线通过 `hermes -p default proactive configure --mode heartbeat` 开启。恢复压力调度使用 `--mode pressure`。比较两个模式时使用独立但初始状态相同的配对数据，保持模型、工具、来源、预算和观察时长一致。可用 `runs`、`events` 与用户实际采纳结果评估空转、交办响应时间、Token 消耗和打扰次数。

## 文档与实测报告

* [设计规范 V0.5](docs/design-v0.5.md) — 个人 Agent 主动性系统的三层架构、压力动力学与系统不变量
* [Hermes 插件开发指南](docs/hermes-plugin-guide.md) — 基于 `hermes-agent` 源码整理的插件 API、Hook、存储与多 Profile 规范
* [真实联调报告 · Phase 1](docs/live-test-report-phase1.md) — 官方 `deepseek-flash` 发布研究、48.5h 动力学、结构化内务、硬边界与 `pressure` vs `heartbeat` 同预算对照
* [真实联调报告 · Phase 2](docs/live-test-report-phase2.md) — 开放探索与 Ideas 闭环、关怀 Live 投递与 Profile A 回复衔接、满槽共振与僵尸责任、自然语言控制与强杀恢复、12k/15k 小预算冷启动实测

