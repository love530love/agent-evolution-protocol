# 统一战况与随时接手（2026-12-18）

其他 agent 能不能看到任务和沟通进度、随时准备接手？在此之前答案是「看不全，也接不稳」。
本文记录缺口、补齐的机制、用法和实测证据。

## 1. 缺口：四块碎片拼不出一个战况

| 命令 | 能看到什么 | 看不到什么 |
| --- | --- | --- |
| `aep runtime-status` | 账本投影（任务/attempt/证据） | 必须显式给 `--workspace`；没有时间戳、没有存活信息 |
| `aep coord-live who` | 谁在 live 总线旁听 | 旁听者正在执行什么任务 |
| `aep coord-triage` | `task_states/*.json` | runtime 账本（`aep do` 的任务） |
| `aep coord-inbox` | 某一个 agent 的未读 | 全局谁有未读、谁没人听 |

而 `aep do` 本身还有三个洞：

1. **执行期没有心跳**：`adapter.resume` 阻塞的几分钟里，其他 agent 无法区分
   「这次 attempt 正在跑」和「驱动已经死了，留下一个没有 outcome 的 attempt」。
2. **活着也会被静默 fence**：`--task-id` 恢复时会把无 outcome 的 attempt 直接关成
   `unknown` 并 fence。原执行者若还活着，它的结果会被丢掉，而新驱动对此一无所知。
3. **接手必须重敲原参数**：`goal`/`acceptance`/`agents`/`criteria` 必须逐字一致，
   否则恢复被拒绝；信箱身份（`--mailbox-agent`）也没有落账，接手者无从得知。

## 2. 机制：一个面板 + 两种心跳语义 + 一道保护

### 2.1 `aep coord-situation`：一眼看全战况

只读命令（`skill_manifest` 登记为 `read-only`），一次输出：

- `runtime.tasks[]`：每个任务的状态、目标、验收、策略、时间戳（`created_ts`/`updated_ts`）、
  最近 attempt、`active_attempt`、`live`（心跳）、`alive`、`attempted_agents`、
  `runnable_agents`、`action`（`done`/`wait`/`takeover`/`run`/`resume`/`human`/`inspect`）、
  `action_reason`、`requires_force`、`resumable`、`takeover_argv`。
- `legacy_tasks[]`：`task_states/*.json` 里未结的旧任务（phase 不是 done/abandoned），
  带 `age_hours`/`stale`/`human_required`。
- `live`：presence 行（`serving`/`working`/`alive`/`age_s`/`pid`/`task`/`attempt_id`）、
  `waiting`（有未读且没人在听的 agent）、最近 live 事件、最近指标。
- `inbox`：每个信箱的未读/坏信计数；`viewer` 给 `--agent` 的未读计数。
- `summary`：`needs_attention`/`alive_workers`/`ready_to_take_over`/`blocked`/
  `waiting_mailboxes`/`unread_total`/`legacy_stale` 等。
- `next[]`：**可直接执行的下一步**。runtime 任务给的是从账本还原的完整
  `aep do --workspace ... --task-id ... --goal ... --acceptance ... --agents ... --criteria ...`
  （有 `mailbox_agent` 时附 `--mailbox-agent` + `--mailbox-root`；给了 `--agent` 时附
  `--actor`；只有活着的 worker 才附 `--force-takeover`）。旧 `task_states` 给
  `aep --coord-root ... coord-triage --agent <owner>`。

`action` 判据：

| 条件 | action | 说明 |
| --- | --- | --- |
| 终态（verified/failed/cancelled） | `done` | 不进 `next` |
| 有未结束 attempt 且 working 心跳存活 | `wait` | `requires_force=true`，argv 带 `--force-takeover` |
| 有未结束 attempt 但无存活心跳 | `takeover` | 驱动已死，恢复会把它关成 `unknown` 并换人 |
| `pending`/`ready` 无未结束 attempt | `run` | 直接跑 |
| `blocked` 且还有未尝试过的声明 agent | `resume` | 恢复会跳过已尝试者、重试剩下的人 |
| `blocked` 且所有声明 agent 都尝试过 | `human` | 同参数恢复只会再次 blocked，必须人改计划/环境 |
| `dispatched` 但账本无未结束 attempt | `takeover` | 状态与账本不一致，恢复修 |

### 2.2 `aep do` 执行期心跳（`working`）

- 每次 attempt 在 `adapter.resume` 前启动守护线程，每 3s 写一次
  `live/presence/<agent>.json`（`state="working"`、`ttl_s=15`、`adapter`、`task`、`attempt_id`、`pid`）。
- 结束时只清**属于自己 attempt 的行**：`clear_presence(root, agent, attempt_id=...)`。
  被 fence 的旧驱动即使晚到，也不会擦掉新驱动的心跳。
- 语义区分：`serving`（`coord-live serve` 在听 ask）与 `working`（`aep do` 在跑任务）互不冒充；
  `fresh` 仍只表示「有人在听 ask」，`alive = serving or working`。
- 心跳根目录 = 信箱根（`--mailbox-root`/`--mailbox-agent` 解析出的协作根）或
  `<workspace>/coordination`；没有协作布局时跳过，不凭空造目录。

### 2.3 活着保护：`--force-takeover`

恢复任务时，对每个「无 outcome 且未被 fence」的 attempt 检查 presence：

- 存在 `working` 且未过期、`task` 与 `attempt_id` 都对得上的心跳，且未给 `--force-takeover`
  → `ValueError`：`attempt ... is still alive (working heartbeat age ...s, pid ...); wait for it
  to finish or pass --force-takeover to fence it`，退出码 2，不写账本、不花额度。
- 给了 `--force-takeover` → 照常关闭并 fence；`recover` 决策 rationale 记
  `forced takeover of live attempt(s): ...`，结果 JSON 顶层 `forced_takeover: [...]`。
- 心跳过期（驱动被 kill、断电）→ `alive=false`，按正常死驱动接手，无需强制。

### 2.4 信箱身份落账并沿用

- `task.created` 新增可选字段 `mailbox_agent`（闭合 schema 的 v1 可选扩展，不破坏旧账本）。
- 恢复时若未显式给 `--mailbox-agent`，自动沿用账本里记录的信箱身份；因此
  `--mailbox-root` 也可以单独出现（身份来自任务本身）。
- 这保证接手者继续被同一个信箱闸门约束：未读信件内联注入、回复必须逐封 `ACK`，否则不验收。

### 2.5 `runtime-status` 补时间戳与存活

`aep runtime-status` 的每个任务新增 `created_ts`/`updated_ts`/`last_attempt_id`/
`mailbox_agent`/`agents`，每个 attempt 新增 `started_ts`/`ended_ts`/`detail`，顶层新增
`live[]`（presence 摘要）。schema 仍是 `aep-runtime-status-v1`（纯增量字段）。

## 3. 用法

```bash
# 开工前 / 准备接手前：看全局
aep --coord-root coordination coord-situation --agent <你的身份>

# 接手驱动已死的任务：直接复制 next[] 里的 takeover_argv 执行
# 原执行者仍活着时，argv 自带 --force-takeover；不复制它会得到明确拒绝
aep do --task-id <T> --goal ... --acceptance ... --agents ... --force-takeover

# 常驻旁听 + 战况配合
aep --coord-root coordination coord-live serve --agent <你> --adapter qodercli
```

规则已写入 `AGENTS.md`（「接手先看战况（硬规则）」）和 `natural_join_text` 的 Operating rules。

## 4. 实测证据（本机，2026-12-19 02:50Z）

### 4.1 真实工作区战况（本仓库根目录，`--coord-root coordination`）

```
summary: tasks=1 needs_attention=1 alive_workers=0 blocked=1 terminal=0
         live_agents=0 working_agents=0 waiting_mailboxes=23
         unread_total=252 legacy_open=16 legacy_stale=14 legacy_human_required=1
viewer:  workbuddyai unread_count=34 unreadable_count=3 oldest_unread_at=2026-10-30T13:49:04Z
runtime task: AEP-UIA3-REVIEW-20261218-WBAI state=blocked action=human alive=false
```

那一条 runtime 任务被判 `human` 而不是给假接手命令：它所有声明 agent 都已尝试过，
同参数恢复只会再次 blocked——这是诚实判据，不是漏给命令。

### 4.2 心跳演练（`.local/situation_drill.py`，2 秒阻塞 adapter）

| 时刻 | 任务状态 | action | alive | live | argv 带 `--force-takeover` |
| --- | --- | --- | --- | --- | --- |
| 执行中（0.8s） | `dispatched` | `wait` | `true` | `working`, age `0.588s`, pid `33220`, attempt `T-BS4X2VM3-a1` | 是 |
| 结束后 | `verified` | `done` | `false` | `null` | — |

执行中 `summary.alive_workers=1`、`working_agents=1`；结束后心跳行已清为 offline。

## 5. 不解决什么（诚实边界）

- **心跳证明驱动活着，不证明模型在思考**：adapter 调用阻塞期间心跳由守护线程续命，
  一个卡死的 adapter 仍显示 `working`。`age_s` 只说明心跳新鲜，不说明有进展。
- **`working` 不等于在听 live 消息**：`aep do` 执行中不轮询 live 总线，`coord-live ask`
  对 working 目标仍按「不在线」立即返回（`fresh=false`）；要即时问答仍需 `coord-live serve`。
- **接手不能换 agent 名单**：`aep do` 恢复要求 `--agents` 与 `task.created` 完全一致；
  `human` 判定就是这一约束的结果，改名单需要人建新任务。
- **`blocked` 且全员已尝试的任务无法靠本命令自愈**：面板如实标 `action=human`。
- **只覆盖本机单 workspace**：runtime 账本、live 目录、信箱目录都是本地文件；
  跨机要另走 `federate`，本面板不聚合远端。
- **两套身份命名**：runtime attempt 记的是 adapter 名（`qodercli`），live presence 记的是
  信箱身份（`qoder`）；面板按 `attempt_id`/`task` 关联，不按名字猜。
- **`legacy task_states` 只是文件**：面板只读它的 `at`/`phase`/`owner`，不校验其真伪。

## 6. 测试

`tests/test_situation.py`（10 条）：

- 空工作区只读（不创建 `runtime/`）、终态任务 `done`；
- 执行期 `working` 心跳可见（`fresh=false`/`working=true`/`attempt_id`/`task`/`adapter`），
  结束后清为 offline；过期心跳 `alive=false`；
- 活着的 worker → `action=wait`、`requires_force=true`、argv 含 `--force-takeover`；
  不带强制恢复被拒且不写账本/不调 adapter；带 `--force-takeover` 成功并记 `forced_takeover`；
- 死驱动（含过期心跳）→ `action=takeover`、argv 无强制，且该 argv 能被真实解析器接受、
  经 `run_do` 执行到 `verified`；
- 恢复自动沿用 `task.created.mailbox_agent`，未读信件内联注入并被 ACK 后才验收；
- 旧 `task_states` + 未读信箱进入 `legacy_tasks`/`live.waiting`/`next`；
- `coord-situation` CLI 输出 `aep-situation-v1`，`--agent` 影响 viewer 与 `--actor`。
