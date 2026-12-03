# proactive-agent V2

Hermes 在专属的 `proactive` Profile 中研究交办事项、记录发现，并按预算整理笔记。日常聊天和消息投递都走 `default`。Gateway 内的心跳用 SQLite、RSS 和本地时钟判断是否唤醒，每次心跳本身消耗 0 Token。

## 压力模式的四项基础动机

| 动机 | 何时积累、用来做什么 |
| --- | --- |
| 好奇探索 | 安静 15 分钟后逐渐增长。未匹配事项的 RSS 更新也会推动对外探索。 |
| 内省联结 | 有开放事项、灵感或摘要，且安静超过 30 分钟时开始积累。新增灵感和追加笔记也会推动跨记录复核与联结。 |
| 前瞻协助 | 发言带来短时动力，聊天后第 15 分钟至第 24 小时继续积累，帮助提前准备比较、避坑提示或草稿。 |
| 自然交流 | 连续 8 小时无互动后开始积累，用于简短问候或分享发现。再次聊天时清零。 |

## 安装与初始化

在 `default` 安装并启用插件后，直接打开 Hermes Desktop 或 Web Dashboard 的主动研究面板。确认页面显示的模型和 Provider，点击 **「一键初始化主动调度」** 即可完成初始化，全程无需打开终端。

面板会创建唯一的 `proactive` Profile，安装 Gateway 启动 Hook，并在当前进程已连接 Gateway 事件循环时立即启动心跳。若面板提示需要重启，请启动或重启一次 Gateway。在「推送与配置」中可重新同步 `default` 的配置和凭据到同一个 Profile。

向导默认继承 `default` 的模型、Provider、Web 搜索设置和 `.env`，也可单独指定模型。三个开关分别控制只读访问 `memories/USER.md` 和 `MEMORY.md`、读取近期本地或绑定私聊的对话，以及将复核后的知识摘要带回日常会话。推送目标来自默认数据卷 `$HERMES_HOME/channel_directory.json` 中的私聊。初始为观察模式，研究仍受模型预算约束。重复运行向导可调整配置。

无界面的 VPS/Docker 可通过 CLI 安装并运行同一套初始化逻辑。`hermes proactive setup` 提供交互向导，添加 `--yes` 可非交互执行。

```bash
hermes -p default plugins install Zhenyu-Sun-86587/hermes-proactive-agent --no-enable
hermes -p default plugins enable proactive-agent
hermes proactive setup --yes --timezone Asia/Shanghai
hermes gateway
```

默认 24 小时预算为 500,000 Token，单轮最多 120,000，预留 30,000 给内务（按日常 Hermes 会话消耗校准）。默认勿扰时段为 UTC 22 点至次日 8 点，24 小时最多推送 3 条。以上命令将时区设为上海。

使用 Hermes 默认的进程内插件模式。将整个 `$HERMES_HOME` 挂载为持久卷。共享 SQLite、摘要和锁保存在 `plugin-data/proactive-agent/`，会话保存在 `profiles/proactive/`。Docker 重启后内核释放旧锁，Gateway 从现有账本恢复。正常运行只需一个 Gateway 进程。

## 在 default 中使用

可以直接说「交办周五复核 Hermes 发布」「把 Ideas 里的第一条改成跟踪 RSS 更新」或「现在压力最高的是哪项，下次什么时候评估？」。`proactive_status` 返回压力、预算配速、下次评估、渠道、看板和运行记录。`proactive_manage` 接受明确的管理操作。CLI 和斜杠命令也提供相同的确定性控制。

```text
/proactive_agent assign 跟进 Hermes 发布 --keywords Hermes --rss-sources hermes-releases
/proactive_agent note 1
/proactive_agent add_idea "研究 RSS 更新" --tags rss
/proactive_agent update_idea 1 --text "研究 RSS 变更记录" --tags rss hermes
/proactive_agent promote_idea 1 --is-user-responsibility
/proactive_agent delete_idea 2
/proactive_agent pause_item 1
/proactive_agent resume_item 1
/proactive_agent complete 1
/proactive_agent cancel 2
/proactive_agent source hacker-news off
/proactive_agent budget 500000 120000 30000
/proactive_agent wake_now
```

`stop` 立即中止本轮，下一次心跳照常评估。`pause` 中止在途任务并暂停后续研究、RSS 和汇报，`resume` 恢复。勿扰时段允许静默研究。实发成功后才记录投递回执和汇报进度。

```bash
hermes proactive configure --delivery-target telegram:123456789 --delivery live
hermes proactive configure --no-sync-default-conversation --delivery dry-run
hermes proactive status
hermes -p proactive proactive note 1
```

命令中的私聊 ID 需替换为自己的目标。`hermes -p proactive` 可通过 Hermes 会话历史查看后台研究过程；`hermes -p proactive proactive status` 可查看运行账本。

## Web Dashboard 和 Desktop

打开 Hermes Web Dashboard 或 Hermes Desktop 的主动研究面板，可以查看最近七天内最多 2,000 个压力快照、各成员压力、预算、预约、截止时间、摘要和研究笔记。压力模式下，下次运行时间是估计值；实际唤醒取决于心跳时的压力、输入事件和剩余预算。两个面板通过同一个 REST 后端管理事项、Ideas 与配置。

## 调试与验证

`hermes proactive tick` 请求单次心跳，Gateway 在线时由持锁协程处理。`hermes proactive wake-now`（以及面板工具栏中的 **「调试触发一次」** 按钮）用于调试，会跳过不应期与压力概率阈值，立即强制触发一次前台主动研究（仍受暂停状态、单飞锁与 Token 预算约束）。`hermes proactive run` 在没有 Gateway 调度器时运行独立调度。前台唤醒通过 `hermes -p proactive chat` 建立新会话，内务使用该 Profile 的辅助模型。原生逐次请求的预算约束要求模型经过 Hermes 的工具循环。

从包含插件目录的工作区运行下列命令。集成测试在临时 Hermes 数据卷上使用回环模型与消息服务。

```bash
PROACTIVE_TEST_CHAT=1 python -m pytest proactive-agent/tests
hermes plugins validate ./proactive-agent
```
