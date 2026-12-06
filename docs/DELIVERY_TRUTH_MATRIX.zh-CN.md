# 唤醒与交付真值表

| 阶段 | 含义 | 是否可称为唤醒成功 |
|---|---|---|
| `DEPOSITED` | 请求写入协作区/队列 | 否 |
| `WINDOW_FOUND` | 找到候选窗口 | 否 |
| `INPUT_SUBMITTED` | 输入事件已发出 | 否 |
| `MESSAGE_VISIBLE` | 原会话中能读到消息 | 否，仅表示消息可见 |
| `AGENT_ACK` | 目标 Agent 明确确认并带事件证据 | 是，表示接单 |
| `WORKING` | 目标 Agent 已开始执行 | 是，表示行动中 |
| `EVIDENCE_RETURNED` | 返回结果、日志或截图 | 是，表示有产出 |
| `VERIFIED` | 结果经回读和验收 | 是，表示任务完成 |

## 强制规则

- 入队不能冒充投递；
- 窗口锚定不能冒充会话接入；
- 输入 API 返回不能冒充消息可见；
- 消息可见不能冒充 Agent 接单；
- Agent ACK 不能冒充任务完成；
- 只有 `VERIFIED` 才能关闭任务。

Computer-use、UIA、CDP 或 MCP helper 超时后，状态必须保持原状态并记录 `TRANSPORT_UNAVAILABLE`，不能自动重放可能重复的外部动作。

## `coord-delivery-status` 的两种「待回复」

`state=DEPOSITED_UNCONFIRMED` 只说明信箱里有文件、没有 ACK，**不说明对方是否被唤醒过**。
0.6.76 起同一条回执直接给出区分依据，0.6.77 起再补一个「能不能唤醒」的结构判据：

| 字段 | 取值 | 含义 |
|---|---|---|
| `desktop` | `NOT_ATTEMPTED` | `commander/state/` 里没有这条 `event_id` 的订单——**从未投递，等下去也不会有回** |
| `desktop` | `DEPOSITED` / `WINDOW_FOUND` / `INPUT_SUBMITTED` / `MESSAGE_VISIBLE` | 投递已尝试，按上表阶段判断，仍不算接单 |
| `wake_route` | `available` | `wake_adapters/<agent>.ps1` 或 `ui_profiles/<agent>.json` 存在，`--dispatch` 有机会真投递 |
| `wake_route` | `none` | 两个文件都不存在——**这个身份在唤醒平面里根本不可达**，`--dispatch` 只会停在 `MAILBOX_ONLY` |
| `next_required` | `CLIENT_BOUND` / `INPUT_SUBMITTED` / `AGENT_ACK` / … | 下一级需要的证据 |
| `target_presence` | `online` / `stale` / `offline` / `unknown` | 目标自己的新鲜在线证据；`stale`/`unknown` 时唤醒会被闸门拒 |

- `desktop=NOT_ATTEMPTED` 且 `wake_route=available` 是**发起方的动作缺失**，不是对方沉默：补
  `coord-send --dispatch` 或 `coord-wake`，或承认这条只是留档；禁止把它写成「已送达待回复」。
- `wake_route=none` 时禁止再补投递：这是**身份设计**（如 `workbuddyai` 只有协作信箱、无桌面窗口，
  见 `docs/AGENT_IDENTITY.zh-CN.md`），不是谁失约。只能走军团房间或用户转达，并在结论里写明通道限制。
- `wake_route` 与派工端用的是同一条规则（`team_dispatch.has_wake_route`）：适配器或 profile 任一存在即
  `available`。`coord-delivery-readiness` 只看 `ui_profiles`，对只有适配器的目标会误报 `PROFILE_MISSING`，
  因此不能拿它当这个判据。
- `target_presence` 不等于进程在跑，也不等于窗口可输入（四层在线见
  `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` §2）。
