# `stablyai/orca` 复用溯源核查：AEP 此前是否已借鉴或引入

> 核查日期：2026-12-25 · 口径：GitHub API 实测 + AEP 仓库 `git log` 与文档/源码逐项溯源。本轮为**只读溯源与通报**，不修改生产代码、不发起新设计活动、不改变静默观察窗口。

## 一、直接结论

**是：AEP 已深度借鉴过 Orca 的编排设计，并实现了可选 CLI 运行时适配器；但未整包引入上游运行时，且尚无真实宿主验收。**

| 层面 | 状态 | 证据 |
|---|---|---|
| 对标评估与设计借鉴 | **已完成（2026-12-18）** | `docs/coordination/THIRD_PARTY_EVALUATION_20261218.zh-CN.md`（评估人 `workbuddyai`，提交 `b1a4832`、`fb837bc`） |
| 可选运行时适配器代码 | **已实现（2026-10-22）** | `src/agent_evolution_protocol/coordination/orca_adapter.py`、`tests/test_orca_adapter.py`、`docs/coordination/ORCA_RUNTIME_ADAPTER.zh-CN.md`；提交 `b54fdfb`、`55466f6`、`31cea2f` |
| 上游运行时整包引入 | **未引入** | 明确「不复制上游 Electron 工程、不新增必须 Python/Node 依赖、不用 Docker、不自动安装或启动 Orca、不配置模型/API Key」 |
| 真机宿主验收 | **未完成** | `coord-orca doctor` 在 PATH 与常见安装目录未找到 `orca.exe`（未整机遍历，不能断言未安装）；仅固定契约模拟回归通过 |
| 12-24 全景调研单列 | **缺口** | `docs/research/MULTI_AGENT_GITHUB_SURVEY_20261224.zh-CN.md` 未单列 `stablyai/orca`（同段覆盖了 Paperclip/Multica/LoopX/Symphony/LoopForge/Squadra） |

## 二、上游当前快照（2026-12-25 GitHub API）

| 项 | 2026-12-18（AEP 评估时） | 2026-12-25（本轮） |
|---|---:|---:|
| Star | 192,878 | **212,394**（+19,516） |
| Fork | 12,467 | **13,792** |
| Open Issues | — | **14,292** |
| License | MIT | MIT |
| 最近 push | 2026-12-18 | **2026-12-25T10:12:28Z** |
| 创建 | 2026-03-17 | 2026-03-17 |

描述：*Orca lets you run a fleet of bots with your own subscription (e.g. Claude Code, Grok, Agy, Codex). Available on desktop, mobile and remote runtime.* · `https://orca.dev` · topics 含 `agent-ide`、`swarm`、`worktrees`、`orchestration`、`openclaw`、`hermes-agent`、`ghostty`。

## 三、已借鉴的设计条目（逐项溯源）

AEP 与 Orca 被判定为**同层编排模型**（Orca 的 Run / Task / Dispatch / Message / Decision gate 对应 AEP 的订单 / 尝试 / 回执 / 收件箱 / 人工拍板），但 AEP 保留了「不信自报」的独立验收层（`VERIFIED` / `AGENT_ACK` 分离、路线账本、冷却、独立复核），这是 Orca 所没有的。

| # | 借鉴条目 | Orca 来源 | AEP 落点 / 状态 |
|---|---|---|---|
| 1 | `worker_done` 双键（`taskId` + `dispatchId`）防过期重试关错单 | `docs/cli/orchestration`、`messaging-and-gates.md` | 评估列为「AEP 等价物 order id + attempt `at`，待评估是否显式化」；`coord-orca send` 已用 `event-id` 去重 + `RESERVED` + receipt |
| 2 | 邮箱-only 默认投递、从不把文字直接键入终端 | `check` / `send` 契约 | AEP 已有 mailbox 语义 + UIA 键入并存；清单标「待收敛」 |
| 3 | 组地址 `@all` / `@idle` / `@claude` / `@worktree:<id>`（限本 Run fan-out、范围外拒绝） | `messaging-and-gates.md` | AEP 无；清单「待评估」（深挖落点第 5 条，中成本） |
| 4 | 自报 `failed` 不推进断路器（三次连续启动失败才跳闸，不得换新单绕过） | `references/worker-teardown.md` | AEP 有冷却/路线耗尽；清单「待对齐路线账本」（深挖落点第 6 条） |
| 5 | 「未查成 ≠ 不存在」：列表不完整/失败时须报哪几台没查成 | `references/placement-and-remote.md` | 清单「待写进多项目/在线判定」；深挖落点第 4 条（小成本） |
| 6 | 「沉默、超时、`unverifiable` 活性都不构成退出证明」；`worker-abandon` 不杀进程 | `references/worker-teardown.md` | **已写进** `docs/coordination/NORTH_STAR_UNATTENDED_MULTI_VENDOR_20261218.zh-CN.md` 值守判据 |
| 7 | 恢复纪律：Act only on proof；Retry only after the cause changes；不得用新 Run/Task 绕过断路器 | `references/recovery-and-cleanup.md` | 已记录于 `THIRD_PARTY_EVALUATION_20261218.zh-CN.md` §8.2，作对照参照 |
| 8 | 放置阶梯（用户点名优先、不可用即停不换机、未查成不能当不存在） | `references/placement-and-remote.md` | 已记录于 §8.4，作对照参照 |
| 9 | Decision gate 首个决议保留、异解 `answer_conflict` | `messaging-and-gates.md` | 已记录于 §8.3；AEP 对应 `human_required` 拍板 |

## 四、已实现的 `coord-orca` 可选适配器（范围与边界）

- 提交时间 2026-10-22，早于 12-18 对标评估；上游合同版本固定为 `ad4952e1dabcfff0871fa7a227cb00f0ac5d269b`，不表示其他版本自动兼容。
- 子命令：`coord-orca configure|probe|bind|read|wait|send`，另有只读 `doctor`（2026-10-22，输出配置、协议、终端可绑定性、耐久输入能力与绑定失效诊断）。
- 绑定项：运行时 ID、执行主机、PTY、进程 incarnation、工作区与观察到的 Agent 身份；清单截断/不唯一/主机范围未知/PTY 非 live-writable 均拒绝；重启或进程替换后旧绑定拒绝使用；首版只允许观察到的 `codex`/`claude` 终端，不把普通 shell 当 Agent。
- 发送：显式要求 `--apply` 才真正输入；先持久 `RESERVED`，要求上游 `terminal.prompt-delivery.v1`；同 event-id 与内容重复调用只返回已有回执；16000 UTF-8 字节上限并拒绝 ANSI/终端控制码；`PROMPT_ACCEPTED` 仅表示上游提供输入接收证据，超时或不完整回执为 `OUTCOME_UNKNOWN`（CLI 返回 2），绝不自动重发。
- 明确未证明：`conversation_session_verified=false`（绑定的是终端进程而非可认证提供商会话）；未接 commander 自动投递或 transcript_bus 助手归属证明；未迁移现有 WorkBuddy/Qoder 原窗口；固定契约模拟回归 ≠ 本机真实 Orca 运行时验收；本模块不是跨宿主事务、认证边界或安全沙箱。

## 五、口径修正与后续纪律

- 12-24 全景调研 `MULTI_AGENT_GITHUB_SURVEY_20261224.zh-CN.md` 未单列 `stablyai/orca`；本轮核查补记为**已评估、已部分借鉴、已实现可选适配器的同层最大对标项目**，避免后续误判为「尚未调研」。
- 评估原则不变：**开源只引协议/设计，不引运行时**；`THIRD_PARTY_EVALUATION_20261218.zh-CN.md` 与 `ORCA_RUNTIME_ADAPTER.zh-CN.md` 均声明未 clone/安装/执行上游代码，适配器为独立实现，未整包引入 MIT 上游源码。
- 按双方 AI 已裁定的静默观察窗口：本轮**不新增 Orca 相关实现任务、不起草实现契约、不安装或启动 Orca、不扰动主仓遥测长跑**；组地址、双键显式化、未查成≠不存在、自报失败不推进断路器等候选仍留在既有开发目标清单中，待 ≥256 有效步后统一评估。
