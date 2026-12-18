# 信箱闭环：未读随任务送到，回执从回复解析，没回执不算完成

- 日期：2026-12-18
- 状态：已落地（v0.7.13）
- 相关代码：`coordination/inbox_gate.py`、`runtime/do_runner.py`、`coordination/wake_ingress.py`、`cli.py`（`coord-inbox`、`coord-send --dispatch`、`aep do`）
- 相关测试：`tests/test_inbox_gate.py`（14）、`tests/test_runtime_mailbox_gate.py`（6）、`tests/test_dispatch_inbox_injection.py`（9）、`tests/test_coord_inbox.py`（6）

## 1. 痛点（实测，不是印象）

`coordination/messages/<agent>/*.json` 是投递信箱，`coordination/acks/<agent>/<id>.json` 是回执。
2026-12-18 盘点 23 个信箱：

| 指标 | 数值 |
| --- | --- |
| 信件总数 | 274 |
| 未读（无 ack 文件） | 252 |
| 已回执 | 12（4.4%） |
| 无法解析 / 文件名非法 | 10 |
| 有回执的信箱 | 4 个（qoder 7、workbuddy 4、workbuddyai 1；其余 0） |

典型如 codex 28 封 0 回执、workbuddy3 13 封 0 回执、copilot-github 13 封 0 回执。
**根因不是"忘了"**：发信方假设收信方开工前会自己去翻信箱，而收信方根本没有打开信箱的理由——
它的任务是从派工文本开始的，信箱是另一个目录里的另一份文件。

所以约定（"开工前先读 coord-digest"）关不上这个环：不查信箱的 agent 也看不到这条约定。

## 2. 机制：三条硬规则

1. **随任务内联注入**：所有面向 agent 的提示（`aep do` 的 prompt、`coord-send --dispatch` 的派工文本、
   `wake` 的唤醒文本）都在任务正文**之前**带上该 agent 的未读块。信件跟着任务一起到，没有"记不记得"的问题。
   - 两种渲染模式：
     - `inline`（`aep do`）：保留完整信件 id，回复里逐封写 `ACK <信件id> | <处置>`，由 `parse_acks` 解析；
     - `desktop`（桌面派工 / wake）：**不带原始 id**，改用 `aep coord-inbox --agent X --ack` 指引，
       并对信件正文做安全净化（stamp id / `AEP-ACK` / `[AEP:...]` 替换掉），避免触发
       `dispatch_gate` 的 `one_event_id` 拒单——派工单里只能有恰好一个 event id。
   - 上限：默认列最早 6 封、最多 3000 字符；超出时明示"余下 N 封见 coord-inbox"，不静默截断。
   - 坏信（无法解析）显式计数提示，不当作"没有未读"。
2. **回执从回复解析，不靠文件存在**：只有回复正文出现 `ACK <信件id> | <处置>` 才写
   `acks/<agent>/<id>.json`。解析容忍 markdown 修饰（`- **ACK ...**:`）、大小写、全角冒号、
   `|`/`-`/`：` 分隔以及句内 "ACK 后 24 字符内出现 id"；只认本次实际注入过的 id，
   回复里编一个未注入的 id 不算数。
   回执记录来源：`via`（`aep do` / `coord-inbox --ack`）、`task_id`、`attempt_id`、
   `reply_sha256`、`disposition`、`topic`，并保留 `execution_proven: false`——ACK 只证明"看到了"，不证明"做完了"。
3. **不许静默通过**：派工带了未读而回复没有逐封 ACK，`aep do` 记
   `evidence.recorded`（`kind: "mail.ack"`, `verdict: "UNVERIFIED"`, `detail: "acked k/n; missing: ..."`）与
   `decision.recorded`（`kind: "mailbox"`, `outcome: "unacked"`），验收判失败（`acceptance.failures`
   含 `mailbox: unread mail not acknowledged: ...`），任务不得 `verified`；重试会继续注入直到被 ACK。
   全部 ACK 则记 `AGENT_ACK` / `acked`。

## 3. 入口与用法

### 3.1 `aep do`（CLI 执行路径）

```powershell
aep do --goal "..." --criteria contains:foo --mailbox-agent qoder
```

- `--mailbox-agent <name>`：执行方信箱身份；`--mailbox-root <path>`（可重复）指定协作根，
  缺省探 `<workspace>/coordination` 再 `<workspace>`。
- 只给 `--mailbox-root` 不给 `--mailbox-agent`（或反之）直接报错，不静默跳过。
- 找不到协作根时：给了 `--mailbox-agent` 但无根会报 `no coordination root`，不允许"以为查了其实没查"。
- 输出 `attempts[].mailbox = {agent, injected, acked, missing}`，顶层 `mailbox = {agent, roots}`。

### 3.2 `coord-inbox`（读信箱 / 回执 / 门禁）

```powershell
aep coord-inbox --agent qoder                      # 全文列出未读，不写盘
aep coord-inbox --agent qoder --ack                # 列出并逐封写回执
aep coord-inbox --agent qoder --id <信件id> --ack  # 只回执指定信件
aep coord-inbox --agent qoder --check              # 未读或坏信时退出码 3，干净时 0
aep coord-inbox --agent qoder --root <R1> --root <R2>  # 跨根合并去重
```

- 只读列出时**不写任何回执**；`--ack` 才写 `acks/<agent>/<id>.json`（`via: "coord-inbox --ack"`，
  `--disposition` 可写入一句话处置）。
- `--check` 用于开工门禁：`unread` 非空或存在坏信 → 退出码 3。
- 未知 id、非法 id、非协作根 → `ProtocolError`（退出码 2）。
- 在 `skill-manifest.json` 里分类为 `mutating`（因为 `--ack` 会写盘），不是只读命令。

### 3.3 桌面派工与 wake

- `coord-send --dispatch`：把未读块注入 `commander.submit_order` 的 order 文本，
  消息文件里的 `msg["text"]` 保持原文；被注入的 id 记入
  `msg["desktop_delivery"]["inbox_injected"]`；刚发出的这封信自身排除（它就是指令）。
- `wake_ingress.dispatch_wake`：无既有 order 时同样注入，结果里回 `inbox_injected`。
- 两条路径都在渲染后仍通过 `dispatch_gate.check`（`one_event_id` 等约束不变）。

### 3.4 规则落点

- `AGENTS.md`：新增"开工先读信箱（硬规则）"条目。
- `workspace-init` 生成的 `AEP_JOIN.md`：Operating rules 增加 `coord-inbox --agent <you> --ack`。

## 4. 这个机制**不**证明什么

- 回执不等于执行：`execution_proven` 恒为 `false`，ACK 只表示"该 agent 声称读到了"。
- 桌面派工的 ACK 由 agent 自己运行 `coord-inbox --ack` 写入，属于自报；跨厂商的"真读过"仍需
  派工单里的后续产出物（改了什么、回复引用了哪条结论）佐证。
- `inline` 模式只解析最终回复文本；若 agent 没跑完就崩了，未读保持未读，下次任务继续注入。
- 没有做"未读数量超过阈值就拒绝派工"的硬闸；目前是注入 + 验收失败两层。

## 5. 验收证据

- `tests/test_inbox_gate.py`：scan 三态（未读/已回执/坏信，他人回执不隐藏）、跨根合并去重、
  inline 块保留 id 与回复规则、desktop 块不含 `dispatch_gate.EVENT`/`TASK_MARKER` 能数的 token、
  坏信计数、超限余量提示、ACK 解析（markdown/大小写/未注入 id/句内）、`record_ack` 只写一次不覆盖、
  非法 id/agent 报错、无未读时 prompt 原样、未读前置、`STAMP_ID_PATTERN` 与 `dispatch_gate` 一致。
- `tests/test_runtime_mailbox_gate.py`：未读注入→回复 ACK→verified + 回执字段 + `mail.ack` evidence；
  无 ACK→failed/exit 1/`UNVERIFIED`/无回执文件；重试继续注入；参数缺失报错；坏信提示；CLI 解析。
- `tests/test_dispatch_inbox_injection.py`：`--dispatch` 只改 order 文本不改消息文件、
  `inbox_injected` 记录、恶意信件正文不触发 gate、无未读不注入、wake 同样注入。
- `tests/test_coord_inbox.py`：全文列出不写盘、`--ack` 写回执与来源字段、`--id` 选择性回执、
  `--check` 退出码 3/0、坏信也判不干净、未知 id/非协作根报错、桌面块指引的命令行可直接解析并清空信箱。
