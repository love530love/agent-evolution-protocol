# 切片 0：无人值守竖线（runtime 内核 + 两家 CLI 适配器）

- 日期：2026-12-18
- 依据：`NORTH_STAR_UNATTENDED_MULTI_VENDOR_20261218.zh-CN.md`（R1–R10）、`VENDOR_CLI_SESSION_PRIMITIVES_20261218.zh-CN.md`（五家实测）
- 原则：不另起仓库、不做大爆炸重写；在现有包里长出新内核 `runtime/`，旧 `coord-*` 全部保留（strangler fig）。

## 0. 切片目标与退出条件

**目标**：一条真实小任务，从 `aep do` 进入 → 账本落盘 → CLI 适配器派给 qodercli / copilot → 读回 → 独立验收 → 终态；中途杀掉一个执行者，另一个接手，不重复已发生的外部动作。

**退出条件（全部满足才算切片完成）**：

1. 一道真实小任务（如「只读评审某个文件并给出三条结论」）由 qodercli 或 copilot 完成，**0 次人工传话**；
2. 暗号法契约测试通过：resume 能回出上一轮暗号（`QINGJIAO-7319` 同款）；
3. `kill -9` 正在执行的 agent 后，另一家接管，**接管时间 ≤ 60 秒**且账本可复述接管链路；
4. 注入 `quota_exhausted` 后触发接管，**不重复已 COMMITTED 的外部动作**；
5. 旧执行者恢复后写入被 fencing 拒绝；
6. 全量测试通过，发版（版本三处 + CHANGELOG + tag/push/Release + 对账 `0 0`）。

**明确不做（本切片）**：不改桌面 UIA/OCR 适配器；不做多机；不做完整 DAG 调度（先线性 + 单任务）；不做新 UI。

## 1. 事件信封（账本唯一写入形态）

```json
{"v": 1, "id": "evt_<ulid>", "ts": "2026-12-18T17:20:00+08:00",
 "type": "attempt.started", "actor": "workbuddyai",
 "idem_key": "task:T1:attempt:1", "data": {}}
```

- 追加-only JSONL：`<workspace>/runtime/events.jsonl`；派生索引 `<workspace>/runtime/index.sqlite` 可随时删掉重建。
- 未知字段拒绝（schema 先行）；新增可选字段保持 v1，删/改名/改义升 v2。
- 幂等：同一 `idem_key` 重复写入只生效一次，回放可复现同一状态。

**切片 0 的事件类型**（够用即可，不预埋）：

`task.created` · `task.state` · `attempt.started` · `attempt.ended` · `message.queued` · `message.delivered` · `message.acked` · `evidence.recorded` · `lease.acquired` · `lease.released` · `quota.signal` · `decision.recorded`

## 2. 四个实体（最小集）

| 实体 | 字段 | 状态机 |
|---|---|---|
| **Task** | id、goal、acceptance、budget、state | `pending → ready → dispatched → blocked → verified / failed / cancelled` |
| **Attempt** | id、task、agent、transport、session_id、outcome、cost | `started → ended(outcome: succeeded/failed/unknown)` |
| **Evidence** | id、attempt、kind、sha256、producer、verdict | `UNVERIFIED → AGENT_ACK → VERIFIED`（只升不降；`UNKNOWN` 独立） |
| **Lease** | resource、owner、ttl、fencing_token | `acquired → released / expired` |

回执状态（不是 bool）：`DELIVERED` / `VISIBLE` / `ACKED` / `VERIFIED` / `UNKNOWN` / `FAILED`。
`UNKNOWN` 时**禁止自动重试**；只有「原因变了」或 `human_required` 决议后才能再发。

## 3. 适配器五动词（`adapters/`）

```text
list_sessions(agent, cwd) -> [{session_id, title, updated_at}]
resume(agent, session_id, prompt, cwd, timeout) -> {receipt, text, session_id, exit_code}
send(agent, session_id, text) -> {receipt}
read(agent, session_id) -> {text, at}
observe(agent, session_id) -> {alive, state, evidence}
```

- 阶梯：`cli`（qodercli / copilot 先做）→ `mcp`/`acp` → `desktop`（现有 UIA/OCR 兜底，本切片不动）。
- 契约测试固定覆盖本周实测的坑：**退出码不可信**（只看结构化 stdout/stderr）、`codebuddy -r` 按 cwd 分库、`codex -C` 必须放 `resume` 前、`claude` 过滤证书警告、`qodercli` 跳过 3 个无效 MCP。
- 每个适配器必须带 `probe` 函数：先探针、后派工；探针失败写 `BLOCKED_*` 状态而不是假装能跑。

## 4. `aep do` 竖线

```text
aep do --goal "..." --acceptance "..." --agents qodercli,copilot --budget 20m --workspace <dir>
```

流程：写 `task.created` → 选适配器（探针）→ `resume`/`send` → `message.delivered` → 轮询 `read`/`observe` → 结果落 `evidence.recorded` → 独立验收（判据来自 `--acceptance`）→ `task.state verified|failed|blocked`。全过程只写账本，不写散落文件。

## 5. 故障注入矩阵（每项都要有可复算记录）

| 注入 | 期望 |
|---|---|
| `kill -9` 执行中的 CLI 子进程 | 看门狗发现 → 接管包 → 另一家接手；账本保留旧 attempt |
| 注入 `quota_exhausted`（信号文件/结构化输出） | 同任务换 agent；不重放已 COMMITTED 的动作 |
| 旧执行者恢复后写入 | fencing token 拒绝，状态不变 |
| 账本损坏/索引丢失 | 删 sqlite 后从 events.jsonl 重放，状态一致 |
| 重复投递同一 `idem_key` | 只生效一次 |

## 6. 宿主机预算（硬上限，写进默认配置）

- 同时执行中的 CLI 子进程 ≤ 2（本机 35 GB 空闲磁盘、桌面要留给人用）；
- 每任务墙钟上限、每厂商 token/credit 上限；超限 → `blocked` + `human_required`，不静默续；
- 不抢前台：本切片只用 CLI（无窗口），桌面适配器保持 v0.7.11 的 `PrintWindow` 约束；
- 每个子进程有超时与回收；不留孤儿进程（杀树顺序：先杀树 → join reader → 关管道）。

## 7. 时间表

| 天 | 交付 | 退出判据 |
|---|---|---|
| D0（今天） | 本文档 + 任务列表 | 已提交 |
| D1–D3 | `runtime/ledger.py` + 重放 + 单测 | 重放/幂等/损坏恢复测试过 |
| D4–D7 | `adapters/cli/qodercli.py`、`copilot.py` + 暗号法契约测试 | 两家各跑通一次真会话 |
| D8–D10 | `aep do` 竖线 | 一道真实小任务 0 人工传话完成 |
| D11–D14 | 故障注入 + 过夜演练 + AAR + 发版 | 退出条件 1–6 全过 |
