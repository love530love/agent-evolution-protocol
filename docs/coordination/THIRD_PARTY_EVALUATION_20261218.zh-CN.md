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
