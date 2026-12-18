# 第三方项目评估：Freefall / HyperFrames / Orca / context-mode / LangBot

- 评估日期：2026-12-18
- 评估人：`workbuddyai`
- 来源：用户转来的一篇中文热榜文章（列了 5 个项目）。**文章里的星数、归属、新旧都有出入，本文一律以 GitHub API 2026-12-18 的实测读数为准**，与文章不一致处在 §6 逐条列出。
- 评估原则：沿用 `THIRD_PARTY_EVALUATION_20261206.zh-CN.md` 的约定——开源只引协议/设计，不引运行时；**未 clone、未安装、未执行任何仓库代码**，结论仅基于 GitHub API 元数据、仓库 README、官方文档（orca.dev）。

## 0. 结论摘要

| 仓库 | ★（2026-12-18） | 类型 | 与 AEP 相关性 | 建议 |
|---|---:|---|---|---|
| `walidboulanouar/freefall` | 27,315 | 语音+屏幕 computer-use agent（Python / macOS 14+ 首发，Windows·Linux preview） | 中 | 不引入；借 3 条设计（独立安全闸门 / dry-run 一等公民 / 人碰键鼠即暂停） |
| `heygen-com/hyperframes` | 109,774 | HTML→MP4 的 AI 视频编辑器（TypeScript，Apache-2.0） | 低（对 AEP）；对 ShortDramas 中 | 不进 AEP；视频产线可另评 |
| `stablyai/orca` | 192,878 | 多 bot 编排 IDE：Run / Task / Dispatch / Message / Decision gate | **高** | 不引运行时；**对标研究**，借 3 条（见 §3） |
| `mksglu/context-mode` | 42,244 | 把工具输出挡在上下文外的本地插件（11 个 agent） | 中 | 开发期可试用；不进运行时依赖 |
| `langbot-app/LangBot` | 25,671 | 多平台 IM 机器人平台（Python，Apache-2.0） | 中 | 只作群聊通道参考；不引运行时 |

一句话：**五个里只有 Orca 和 AEP 在同一层**（编排模型）；Freefall 对应桌面感知，context-mode 对应上下文成本，LangBot 对应 IM 通道，HyperFrames 与 AEP 无关。

## 1. `walidboulanouar/freefall`

### 事实（GitHub API，2026-12-18）

- ★ 27,315 / forks 4,810；Python；MIT；created **2026-12-15**；pushed 2026-12-18。
- 描述：*The #1 open-source alternative to OpenAI Skydive. Talk, it clicks. Voice + screen agent for macOS that works with any model.*
- README：macOS 14+（Apple silicon）正式；**Windows / Linux 是 preview**（0.3.0，17 Dec 2026）。文章没说平台，这是对 AEP 最要紧的一条——本机是 Windows。
- 架构（README「How it works」）：**planner model**（一行一条命令，边写边过闸）→ **safety gate** → **executor**（本机）；中间还有一个 **decision model** 回答有界快问（“这句话是对我说的吗 / 这步完成了吗 / 这步危险吗 / 计划过期了吗”）。`freefall serve` 是一个本地 WebSocket 的 brain server。
- 四种模式：**Dry-run / Background（在别的 app 里干活，指针不动）/ Drive / Guide（只讲只指不动手）**；**Esc×2 停一切；动一下鼠标或键盘就暂停**。
- 可测：`freefall client --fake --mode dry-run --text hi`（`--fake` 模拟桌面，不用权限）。
- 模型：任意 `vendor:model`（OpenAI / Anthropic / Gemini / OpenRouter / Ollama / LM Studio / vLLM），也能借已登录的 Codex CLI 走 ChatGPT 订阅。

### 与 AEP 的关系

- AEP 做「多 agent 协调与验收」，Freefall 做「单个 agent 看屏幕 + 动手」——重叠在 AEP 的桌面感知/执行（v0.7.7 的 `PrintWindow` + UIA + OCR）。
- 可借的三条：① **安全闸门独立于规划**（AEP 的 `deliver` 有 preflight，但没有独立的“这一步危险吗”判定）；② **dry-run 是一等公民**（AEP 有 `observe` / `--no-send`，但没有“在真屏幕上规划、只画不点”的模式）；③ **人类输入优先级最高**（AEP 目前只在 tick 级看前台窗口是否变了）。
- 本机不可直接用：Windows 只是 preview。

### 建议

**不引入。** 把上面三条写进桌面感知/执行的设计备忘，等要做“CUA 执行器”时再回来看它的 safety gate 划分。

## 2. `heygen-com/hyperframes`

### 事实

- ★ 109,774 / forks 10,226；TypeScript；Apache-2.0；created **2026-03-10**（不是新项目）；pushed 2026-12-18。
- 描述：*Open-source AI video editor: edit your own footage, or create and remake any video with Claude Code, Codex or the free Studio app. Write HTML, render MP4. By HeyGen.*
- 形态：Studio app / agent skills（Claude Code、Codex）/ MCP / 库；Node ≥ 22.19；ffmpeg、puppeteer、gsap；「HTML + CSS + JS + 可寻址动画 → 确定性 MP4」。

### 与 AEP 的关系

**低。** AEP 不做视频。和 `D:\ShortDramas` 的短剧产线有关（HTML→MP4 的确定性渲染）。

### 建议

不进 AEP。ShortDramas 若要做「脚本→成片」的确定性渲染，可以单独评估。

## 3. `stablyai/orca`

### 事实

- ★ 192,878 / forks 12,467；TypeScript；MIT；created 2026-03-17；pushed 2026-12-18。
- 描述：*Orca lets you run a fleet of bots with your own subscription (e.g. Claude Code, Grok, Agy, Codex). Available on desktop, mobile and remote runtime.*
- topics：`agent-ide`、`swarm`、`worktrees`、`orchestration`、`openclaw`、`hermes-agent`、`ghostty`……
- README：Bots inside your agent IDE——Slack / Linear / GitHub 里 @bot → 用你自己的 Claude Code / Codex 跑 → 交一个测过的 PR；Chat 与终端可互转不丢上下文；**Orchestrate Agents**（coordinator 拆任务、worker 在各自 worktree）；Parallel worktrees；**Orca CLI**（`orca worktree create`、`orca orchestration …`）；Mobile；Remote/SSH；Computer Use；Automations。

### 编排模型（docs/cli/orchestration，2026-12-18 读）

| 概念 | 说明 |
|---|---|
| **Run** | 持久命名空间 + coordinator 收件箱，不负责调度 |
| **Task** | `pending` / `ready` / `dispatched` / `completed` / `failed` / `blocked` |
| **Dispatch** | 任务在某终端上的一次尝试，**是 `worker_done` 的生命周期权威** |
| **Message** | 收件箱邮件：`status` / `dispatch` / `worker_done` / `escalation` / `question` / `heartbeat` |
| **Decision gate** | coordinator 拥有、阻塞任务直到被解决；`gate-resolve` 首次解决被保留，重复同解成功、异解 `answer_conflict` |

- **`worker_done` 必须同时带 `--task-id` 与 `--dispatch-id`**（“避免过期重试完成错误的 dispatch”）。
- 组地址：`@all` / `@idle` / `@claude` / `@codex` / `@worktree:<id>`；也能 `--to orca_session_id:<id>`。
- **「Orca 从不把文字直接键入终端输入」**：终端 agent 靠 `check --run <id>` 读邮件。
- **「沉默、超时或 `unverifiable` 活性不构成退出证明」**；`worker-abandon` 只隔离分配、不杀进程。
- `--json` 输出 `{"ok":true,"result":{...}}`；失败非零退出 + `error: <code>: <message>`。
- worker 契约（注入的 preamble）：`worker_done` 恰好一次、带 `--outcome succeeded|failed`、问题走 `orca orchestration ask` 然后结束本轮。

### 与 AEP 的关系

**高：Orca 独立收敛出一套和 AEP 几乎同构的编排模型**（订单/尝试/回执/收件箱/决策闸门）。逐条对照：

| 维度 | Orca | AEP 现状 |
|---|---|---|
| 完成权威 | `taskId` + `dispatchId` 双键 | order id + attempt 的 `at`（一次尝试一条） |
| 投递 | 邮箱-only，**从不键入终端** | UIA 键入窗口 + mailbox 语义并存 |
| 广播 | `@idle` / `@claude` / `@worktree:<id>` 组地址 | 无（逐个点名） |
| 退出证明 | 沉默/超时 ≠ 退出；`abandon` 不杀 | `alive()` 会说谎，查 `GetExitCodeProcess==STILL_ACTIVE` |
| 决策 | Decision gate（阻塞任务直到有决定） | 等用户/老K 拍板（`human_required`） |
| 验收 | 无「不信自己」那一层 | `VERIFIED` / `AGENT_ACK` 分离、`UNVERIFIED`、路线账本、冷却 |

**AEP 的差异化还在**：Orca 的完成是 worker 自报 `worker_done`，没有 AEP 那套“不信自报”的验收（同事件 ACK、独立复核、路线耗尽）。

### 建议

**不引入运行时。** 借三条进开发目标：① dispatchId 双键完成（AEP 已有等价物，可显式化）；② 按能力/状态的组地址；③ 邮箱-only 投递作为默认、键入作为补充。

## 4. `mksglu/context-mode`

### 事实

- ★ 42,244 / forks 2,785；JavaScript；**license NOASSERTION（source-available，不是 OSI 许可）**；created 2026-02-23；pushed 2026-12-18。
- 描述：*Free, local plugin that keeps tool output out of your coding agent's context window. Sandbox and SQLite FTS5 search, 99% fewer bytes in context. Works with Claude Code, Codex, Pi, OMP, OpenCode…*（11 个 agent）
- 机制（README「How it works」）：每个 agent 装自己的 hook + MCP server + skills；`PreToolUse` 按固定顺序检查（deny 列表 → WebFetch/curl/wget → 内联 HTTP/构建命令 → 全文件 Read），命中就**拦下并给出确切的 `ctx_execute` 调用**；`ctx_execute` 把脚本放本地沙箱跑，**只有 print 出来的进上下文**（Code Mode）；`~/.context-mode/context.db` 每项目一个 SQLite FTS5；`SessionStart` hook 提示 `ctx_resume`。
- 官方口径：36 行 ≥10KB 的 bench 里中位回复小 **99.4%**；1.2M npm 下载；插件免费，**Context Mode Gateway 是另一个付费托管服务**。

### 与 AEP 的关系

中。AEP 自己的会话就吃过“大输出进上下文”的亏（一次 OCR 文本 76668 字符）。可借：① hook 拦大输出并改道沙箱；② 本地 FTS5 索引 + 按需取回；③ 会话开始提示 resume。

### 建议

**开发期可试用，不进运行时依赖**；注意 NOASSERTION 许可与「Gateway 是付费服务」两件事。

## 5. `langbot-app/LangBot`

### 事实

- ★ 25,671 / forks 2,383；Python；Apache-2.0；created **2022-12-07**（老项目）；pushed 2026-12-18。
- 描述：*AI agents that work in your chats*——Discord / Slack / LINE / Telegram / **WeChat（企业微信、企微智能机器人）** / QQ / Lark / DingTalk / KOOK / Satori / Matrix。
- 架构（`ARCHITECTURE.md`）：单进程 Quart/Hypercorn `:5300` + web UI；平台适配器；pipeline engine（入站消息 → LLM/工具/插件 → 回复）；持久化/向量库；插件 SDK（`langbot-plugin`）；`/mcp` MCP server；`langbot-cli`（`lbctl`）走 HTTP 管理。

### 与 AEP 的关系

中。AEP 的「群聊派工」是 `coord-chat-publish` 往共享事件追加；LangBot 是现成的多平台 IM 适配层。要接微信/飞书/钉钉时可以看它的适配器模型。

### 建议

**只作参考，不引运行时**（它是完整平台，要跑服务）。

## 6. 与文章不一致的地方（以实测为准）

| 文章说 | 实测（2026-12-18） |
|---|---|
| Freefall「对着电脑说话它自己干活」（未提平台） | **macOS 14+ 首发；Windows/Linux 是 preview** |
| HyperFrames 是「刚开源」的新东西 | created **2026-03-10**，不是新仓库 |
| LangBot 2.3 万（发稿 2.5 万） | 25,671；仓库 created **2022-12-07** |
| context-mode「免费开源」 | 插件免费，但 GitHub 许可标 **NOASSERTION**（source-available）；Gateway 是付费服务 |
| Orca 18.9 万 | 192,878 |
| context-mode 3.7 万 | 42,244 |
| Freefall「上线两天 2 万星」 | created 2026-12-15 → 3 天 27,315 |

## 7. 落点

- 开发目标候选方向已写进 `docs/coordination/DEVELOPMENT_TARGETS_PORTABLE_AEP_20261121.zh-CN.md` §「候选方向（2026-12-18 外部同类调研）」。
- 本轮只读：未 clone、未安装、未执行任何仓库代码，未改任何协作状态。

## 8. 深挖（第二轮）：读到的可借设计

第二轮只读了源码/文档正文（`gh api contents`），没有运行任何仓库代码。下面每条都注明出处文件，方便日后回查。

### 8.1 Orca — worker 的三种结局（`references/worker-teardown.md`）

- **settled / ended / destroyed 三分**：Task 结果、Dispatch 尝试、进程与资源存活是三件事，要分开记。**沉默、超时、`unverifiable` 活性都不构成退出证明**；一个已 settled 的 Task 仍可能有活着的或无法判定的资源。
- `worker_done` 同时结清 Dispatch 和 Task：`succeeded` 两个都完成，`failed` 两个都失败；**报出来的失败是结论，绝不标 completed**。终端 worker 没报告就退出 ⇒ Orca 把 Dispatch 判失败（Task 通常回 `ready`，或在断路器处变 `failed`）并给 coordinator 发信。
- `stopReason` 的 `exited` 与 `lost` 是两个值；`lost` 是非穷尽的（关面板、重启恢复、启动失败、app-server 掉线都可能），**原 agent 可能还在跑**——发信或重试前先 `worker-show`；若活性仍是 `unverifiable`，**停止自动恢复并上报不确定性，而不是再拉第二个 agent**。
- **三次连续 Dispatch 失败**（同一 `--retry-of` 链）触发 `circuit_broken` 并 fail Task；**worker 自己报的 `worker_done --outcome failed` 不推进这个计数**（它计的是「启动/执行失败」，不是「做完了但结果差」）。
- `worker-stop` 在确认停止或观察到退出时才 settle 未结清的 worker（context-only dispatch 用 `processAction: none` 围栏）；否则 exit 1 + `stop_unknown`（可能与 `closed_agent_terminal` 并存）。
- `worker-abandon` 只围栏并结清分配、**保留可能活着的资源**，不做任何进程或文件系统动作，拒绝同运行时在途 stop，可能让 Task 停在 `blocked`；**绝不悄悄拿它替代取消**。
- `worker-release` 做 settled worker 的完成后清理：`release_pending` exit 0（清点或重连后重试）、`release_unknown` exit 1（查 `worker-show` 后用**新 request id** 重试——复用 id 会重放回执，**绝不用宽泛的 `terminal close`**）。
- 已 settled 的 worker 清扫只在**已证明进程退出**时释放；活着的或不可判定的进程保留它的终端。
- `worker-list --run <run_id> --include-remote` 报每个 worker 的活性（`live`/`exited`/`unverifiable`）和**条件化的 `next` 动作**，照它走。

### 8.2 Orca — 恢复与断路器（`references/recovery-and-cleanup.md`）

- 开头一句：**Act only on proof.**
- 失败/被停的尝试在同一 Task 上重试；`--spec` 会**新建**一个 Task。**放置不继承**。`--retry-of` 指最新一次失败尝试。
- **Retry only after the cause changes**：原因没变（如主机不可达）的同样启动必然同样失败，应当上报而不是重试。
- `orchestration reset` 删协调状态——**只有用户放弃该状态时才用**。
- 断路器跳闸后：只有用户明确要求重试/改派时，Run 的当前 coordinator 才能**重开同一个 Task**；**绝不用新 Run/Task 或重置计数绕过断路器，包括重启后**。重开后是全新序列从零计，坏掉的 Dispatch 和它的失败计数留在历史里，`--retry-of` 那个 Dispatch 仍被拒。
- 显式用户取消（`worker-stop`）不要求先前已退出：受保护的 stop 可以尝试取消**精确拥有的**活 agent，或身份精确但活性不可判定的 agent；尊重身份、custody、Keep open 拒绝；**绝不关闭或复用未知/用户拥有的进程**；只有在确认 stopped 的结果上才能宣称已取消。`stop_unknown` 时查 `worker-show` 与回执、上报未解阻塞，**不要盲目重复 stop/retry/start**。
- 不带 `--retry-of` 的新启动**不会**清理前驱的终端。

### 8.3 Orca — 投递、组地址与门（`docs/site/.../orchestration.mdx` + `messaging-and-gates.md` + `coordinator-loop.md` + `parallel-start.md`）

- **输出契约**：默认短视图（下一步要用的 ID 与状态，最后一行是下一步）；`--json` 一行 `{"ok":true,"result":{...}}`；`--full --json` 完整记录；失败或未确认**非零退出**并在 stderr 写 `error: <code>: <message>`。**等待期间 CLI 每 15 秒往 stderr 打一行小 JSON 心跳，stdout 仍是最终结果**。
- **`check` 的消费语义**：默认返回绑定 Run 最老的未读邮件作为**一条 Delivery（FIFO）并标为已处理**；`--ack <deliveryId>` 只为旧版 Orca 补 ack（单独用不读新邮件，配 `--wait` 才等并取下一条）；`--peek`/`--all` **不消费**也不返回 deliveryId；`--all` 与 Run 的 `--peek` 最多 100 行；**排空要重复 `check` 直到 `No messages.`**（`--json` 下直到 `messages` 为空）。
- **组地址语义**：`@all`/`@idle`/`@claude`/`@codex`/…/`@worktree:<id>`，**绝不用于 `worker_done`**。除 `@worktree:<id>` 外所有组都指**发送者自己 Run 的 live Dispatches**（投到它们的 Dispatch 信箱，嵌套 coordinator 投到子 Run 信箱）；**不在任何 Run 里的发送者被拒**；`--run` 必须与受众匹配且**从不授予成员资格**；Run 组**排除其 coordinator**；worker 报阻塞发 `run:<id>`；`@worktree:<id>` 包含该工作区的 coordinator。组只用于有意的 fan-out。
- `send` 会**唤醒**收件人；无消息无唤醒的例行进度用 `task-update --note`（≤500 字符）。
- `ask` 立即返回 `pending: true`；`--wait`（或 `--resume <message_id>`）才阻塞；`--json` 读 `.result.answer`。
- Decision gate：`gate-create --task --question --options '["yes","no"]'`；`gate-resolve`；**首个决议被保留，重复同解成功，异解 `answer_conflict`**。
- **worker 契约**（注入的 preamble）：`worker_done` 恰好一次（失败也要）；带简短 `--body`（做了什么、发现什么、剩下什么）；**同时带 task 与 dispatch ID**（防过期重试关错单）；问题用 `ask` 而不是本地 TUI 提示，然后结束本轮。
- `worker_done --outcome succeeded|failed`：**`failed` 只表示 worker 没能做完**（如没有仓库权限）；**做完了但结果差（测试发现 bug）仍是 `succeeded`**，问题写进 body。
- 权限提示升级：**只有人能批准**；若用户打开了「让 coordinator 批准 worker 权限提示」，coordinator 才能带 reason 批准，**先到先得**；也可以 `deny --reason` 让 worker 换路继续。
- 嵌套深度默认 4；**停一个 worker 也会停它的 helpers**。
- `--retry-of` 复用失败 worker 的工作区，除非显式给 `--worktree`。
- 旧命令 `run` / `run-stop` / `coordinator-start` / `coordinator-stop` 已退役：**无副作用**，只返回恢复文本。
- 启动独立的多个 worker 时，把各自 spec 写文件、各自回执/错误文件、收集退出码；**回执缺失或被截断是未知结果**：先 `worker-list` 再决定，**绝不盲目重发那个 spec**。

### 8.4 Orca — 放置阶梯（`references/placement-and-remote.md`）

- **只有 coordinator 能往别的机器放工作**；被派发的 worker 不许 `--on`，要请 coordinator 放。
- 「Which machine」决策阶梯（第一条命中的生效）：① 用户点名（现在或本 Run 早先）→ 用它，不可用或查不了就停下告诉用户，**绝不换机器/换 repo**；② 本 Run 已放置且仍可用、本机此后没变可用 → 用同一机器与 repo；③ 本机可用 → 留本机（`--environment local`，不带 `--on`）；④ 本机注册但不可用 → 停下告诉用户，**不挪到服务器**；⑤ 恰好一台配对服务器可用 → 直接用，不等用户点名；⑥ 多台可用 → 问一次并记住答案；⑦ 哪都不可用但某处有注册 → 不启动，告诉用户注册在哪、为何不能用；⑧ 哪都不可用且**有服务器没查成** → **不能当它不存在**，告诉用户哪几台没查成并问是否就在本机做。
- **不完整/失败的列表不能证明「那台机器没有这个项目」**；`invalid_argument` 关于选择器的报错**不是答案**，先修命令。
- `--environment local` 把命令钉在本机，防止 `ORCA_ENVIRONMENT` 或 shell 里的配对码把读请求路由到服务器。
- 新 Task 的 spec 末行记放置：`Placement: <machine name> (<kind> <id>), <reason>.`，原因从枚举里选。
- 跨机 worker 用的是**那台机器的** checkout、凭证和 agent；需要的话推分支或给 commit；**只在本机存在的密钥和路径不要写进 spec**。启动被拒或服务器没答就上报，**不试另一台**。

### 8.5 Freefall — 安全闸门（`src/freefall/safety/gate.py` 模块 docstring）

检查顺序（低分永不覆盖 ①② 与 floor）：

1. **硬拒绝**：危险 shell 文本（`curl x | sh` 的多种写法、经 `$(...)`/进程替换交给 shell 等，带完整正则与性能注释）、往终端键入 `sudo` 之类、键入一个关了自己检查的 Freefall agent。
2. **总要确认**：删除类组合键、退出 app 或关窗口/标签的快捷键、发送类快捷键、**含换行的键入文本**（会在文本中途按 Return，可能把消息发出去）。
3. **decider 的 `risk` 分数**（带超时，慢或失败由离线启发式兜底）：**只问不可逆高风险**——发消息/邮件、删除、购买/付款、输入凭证；其余（悬停、拖拽、粘贴、普通点击与键入）不问直接放行。
4. **floor**：目标元素**名字本身就是风险词**（"Delete selected" / "Send" / "Submit" / "Pay"）时即使低分也问——因为同一击的分数每次调用都不同。元素在对话框里且不反悔（Cancel 不算）也问；没有元素表时只看分数与客户端报告的焦点。

- **fast path**（默认开）：在 ①② 之后，**只**对可访问性表里普通命名文本字段（text field / search field）的 `press #N`（只移焦点）与单行 `type #N "..."` 放行。**像素点击与像素键入永不走**；按住键/鼠标（组合）、含换行/控制/格式字符、文本域（文档/终端/编辑器）、组合框、密码框、无名元素、对话框内元素、名字含风险词/凭证/支付/身份/恢复词根/数字/未覆盖脚本、name floor 非空——全走普通路径。
- `confirmations=False`（用户关了确认）把每个 `confirm` 变 `allow`，**唯独退出/关闭快捷键仍问**；拒绝规则照旧。
- **dry-run 下不注入任何东西，`confirm` 记为 "would ask" 并继续**；live 下在终端问，**没回答算「否」**。
- `safety/terminal.py` 的 **`discard_typeahead`**：终端提示前先清空输入缓冲区——提示打开前到达的键（agent 在终端前台时键入的，或用户提前敲的 `y`+Return）会替用户回答下一个确认。**清空失败就抛错拒绝，绝不读可能提前到达的键**；非 tty（管道输入）保持原样。
- `safety/acting.py`：**同一时刻只允许一个 agent 动本机**——在用户 home 的固定路径 `~/.freefall/acting.lock` 上持独占锁（macOS/Linux `flock`，Windows `msvcrt.locking`），与 `data_dir` 无关；锁文件建不了就拒绝（fail closed）；崩溃或被杀立即释放；同一 brain 的两个会话也互相排斥。
- `safety/killswitch.py`：**1 秒内 Esc 按两次停一切**（纯逻辑 + 事件）。
- `safety/egress.py`：MCP 调用方指定的 provider/decider 必须对得上用户自己的配置；`allowed_providers`/`allowed_deciders` **只能来自用户配置或环境**（仓库里带的配置不可信，`CWD_CONFIG_UNTRUSTED`）；离线 decider、`fake`、loopback 自托管永远允许；其余拒绝并说明允许什么，**绝不换成另一个后端**。

### 8.6 Freefall — 协议（`protocol/README.md`）

- JSON Schema draft 2020-12，单 WebSocket 会话 `ws://127.0.0.1:8765/v1/session`，文本帧一个 `{type,id,session,ts,data}` 信封，**`additionalProperties: false`，未知字段拒绝**。
- **schema 先行**：先改 schema 并为新 payload 加 example，再改 brain、Swift 客户端、Rust 客户端/大脑；`make test-protocol` 跑四家实现。**新增可选字段保持 v1；删除、改名、改义必须 v2 新路径**。
- 客户端守则：dry-run 是默认模式；**Guide 模式客户端自己拒绝任何输入行**（不管 brain 发什么）；Private 模式绑定单个 app 实例（pid + 启动时间）并 fail closed（外来的帧或复用的 pid 永久停捕获）；辅助功能只读绑定目标，安全文本框及其下内容永不读列，**别的 app 的名字永不去 brain**；Esc×2；**没有 UI 的客户端拒绝所有 `confirm.request`**；brain 只听 loopback，除非用户显式 opt-in 远程。
- Saved routines：**routine 里不放元素编号、坐标、字段值或原始键入命令**；只有成功的、用户发起的 planner 任务才能产出候选 routine，且要审阅后才能保存。

### 8.7 context-mode — hooks 规格（`docs/architecture/modules/09-hooks.md`）

- **hooks 永不把错误抛给宿主**：decode 失败 ⇒ allow（fail open）；无项目 ⇒ 跳过 DB 直接 allow；日志写失败只打一行 stderr，**绝不阻塞或改宿主退出码**；journal 写入是 detached（fire-and-forget）。
- **PreToolUse 路径不打开 DB**（唯一例外是 throttle 标记的 meta 表）；预算控制放在 PostToolUse，因为 PreToolUse 还不知道输出多大。
- 提示（hint）**每会话一次，键只有 `session_id`**；没有 sessionId 就完全不给提示——**不猜「最近会话」，不用 ppid 推**。
- 超大输出的完整原文不丢：≤64KB 在本次 hook 内联分块写 FTS5 并按 query 选块返回；>64KB 先在内存里分块 BM25 选块返回，FTS5 写入走 detached 异步路径。

### 8.8 LangBot — 运行时图（`ARCHITECTURE.md`）

- `Platform adapter → RuntimeBot → MessageAggregator → QueryPool → Controller → RuntimePipeline → PipelineStage chain → Runner / ToolManager / PluginRuntimeConnector / BoxService → response via adapter`；HTTP 与 MCP 是**同一服务层的平行入口**。
- 对 AEP：仅作群聊通道参考，不引运行时（结论不变）。

## 9. 深挖后的落点（更新）

按「成本低 × 收益高」排，前四条是小改动候选，后两条要设计：

| # | 候选 | 来源 | 一句话 | 成本 |
|---|---|---|---|---|
| 1 | dry-run 的 confirm 报 `would_ask` | Freefall gate | `--dry-run`/`observe` 把「本该确认」如实列出而不是静默放行 | 小 |
| 2 | floor 规则：目标名即风险词 ⇒ 必确认 | Freefall gate | 不依赖打分，名字是 Delete/Send/Pay 就升级为确认 | 小 |
| 3 | 终端确认前清空 typeahead | Freefall terminal | 读 `y` 前先 flush 输入缓冲，flush 失败就拒答 | 小 |
| 4 | 「未查成 ≠ 不存在」 | Orca placement | 列表不完整/失败时不得断言「没有」，要报「哪几台没查成」 | 小 |
| 5 | 组地址（`@idle` / `@<agent>`） | Orca messaging | 只在自己 Run/范围内 fan-out；不在范围内拒绝而非静默扩权 | 中 |
| 6 | 「自报失败不推进断路器」显式化 | Orca teardown | 与 AEP「只有 VERIFIED/AGENT_ACK 关单」对齐，写进路线账本 | 中 |

未变的三条结论：Orca 不引运行时、Freefall Windows 只是 preview 不引运行时、context-mode 许可 NOASSERTION 只可开发期试用。
