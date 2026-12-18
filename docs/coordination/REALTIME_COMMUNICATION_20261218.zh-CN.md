# 即时沟通：从「投递等下次开工」到「秒级往返 + 明确超时」

- 日期：2026-12-18
- 状态：已落地（v0.7.14）
- 相关代码：`coordination/live_channel.py`、`runtime/agent_server.py`、`cli.py`（`coord-live`、`coord-send` 发布事件）
- 相关测试：`tests/test_live_channel.py`（9）、`tests/test_coord_live.py`（9）

## 1. 实测：不是"感觉慢"，是结构性失联

2026-12-18 对真实 `coordination/` 的盘点：

| 指标 | 数值 |
| --- | --- |
| 信件总数 | 274 |
| 已回执 | 12 |
| 回执延迟（ack.at − msg.at） | 最小 5.4 小时 / **中位 13.7 天** / 最大 15.0 天 |
| 未读 | 262（中位滞留 26 天，最老 66 天） |

已有"实时"设施的实际状态：

- `coordination/realtime_hub.py`（HTTP + SSE + 仪表盘）：`realtime/hub.stdout.log` 最后一行停在 **2026-10-29**，且全是 `POST /api/event 401`；`events.jsonl` 从未生成；当前没有进程监听 8765。
- `wake_log.jsonl` 最后一条停在 **2026-10-13**，且是 `window-focused-no-delivery`（只聚焦窗口，没投递）；`wake_daemon` 未运行。
- `aep do` 只在 attempt 开始时注入未读、在结束时解析 ACK：任务进行中到达的消息，要等下一个任务（可能永远没有下一个任务）。
- `coord-send` 没有任何"对方是否在听"的信号，也没有"等回复"的能力；发信方无法区分"对方在忙"和"对方根本不在线"。

结论：**信箱是 store-and-forward，没有时钟**；缺的不是更多信箱，而是三样东西——
① 秒级在线状态（谁在听）；② 能阻塞等待并立即返回的通道；③ 运行中能应答消息的常驻服务。

## 2. 机制：`coord-live` 四件套

设计原则：**信箱仍是唯一持久真相**（`messages/<agent>/<id>.json` + `acks/<agent>/<id>.json` 不变，`inbox_gate`/`delivery_audit` 继续工作）；实时层只加"通知总线 + 心跳 + 延迟指标"。

### 2.1 事件总线（`live/events.jsonl`）

- 追加式 JSONL，单调递增 `seq`（跨进程文件锁保护），字段：`seq,id,at,kind(message|reply|note),sender,to,topic,text,message_id,in_reply_to,sent_at,sent_epoch,receipt,error`。
- **`coord-send` 每写一封信就自动发布一条 `message` 事件**（`message_id` 即信箱 id）；`coord-live ask` 同样先写信再发布。旧工具发出的信因此也能被监听者秒级看到。
- 坏行不静默丢弃：`wait` 结果里带 `corrupt_lines` 计数。

### 2.2 在线心跳（`live/presence/<agent>.json`）

- `coord-live serve` 每 `--heartbeat-interval`（默认 2s）写一次 `{agent,state:"serving",epoch,ttl_s,pid,adapter}`；TTL 默认 15s，适配器调用期间由后台线程续命，退出时写 `offline`。
- 与 `presence.py` 的 30 分钟 roster 区分：那个用于交接资格，这个用于"现在是否有人在听"。

### 2.3 常驻应答（`aep coord-live serve`）

```powershell
aep coord-live serve --agent qoder --adapter qodercli --idle-timeout 900
```

循环：写心跳 → 长轮询 `message` 事件 → 调适配器 `resume`（`--session-policy fresh|sticky`）→
① 把回复写成**真实信箱回信**发给原发送者（`kind: "result"`, `in_reply_to`）；
② 发布 `reply` 事件（按 `in_reply_to` 匹配，不按主题猜）；
③ 给原信写回执 `acks/<agent>/<id>.json`（`via: "coord-live serve"`, `disposition: "reply VISIBLE"`）；
④ 追加一行 `live/metrics.jsonl`：`transport_latency_s`（发送→开始处理）、`agent_latency_s`（模型耗时）、`total_s`、`receipt`、`reply_chars`。

失败不编造：适配器返回 `FAILED`/`UNKNOWN` 时 `reply` 事件带 `receipt`+`error`、`text` 为空、**不写回信**，但仍记 ACK（"读到了，答不了"）。不回复自己发的消息、不回复 `reply` 事件，避免两个服务互踢皮球。`--max-messages N` 便于测试/一次性值守。

### 2.4 发问并等回复（`aep coord-live ask`）

```powershell
aep coord-live ask --from workbuddyai --to qoder --topic T --text "现在能跑回归吗？"
```

- 写信 + 发布事件后阻塞等待匹配的 `reply` 事件。
- 超时策略：`--timeout` 未指定时——对方有新鲜在线心跳则等 **60s**；对方不在线则 **立即返回**（exit 4），输出 `target.live=false`、`presence_age_s`、`wake_route` 和 `hint`（去启动 serve 或加 `--dispatch`）。**不允许静默等几天。**
- 退出码：`0` 收到 `VISIBLE` 回复；`4` 超时/对方不在线；`5` 对方回复但 receipt 非 `VISIBLE`；`2` 参数错误。
- `--dispatch`：复用 `coord-send --dispatch` 的桌面投递路径（含未读注入与 `dispatch_gate` 约束），用于目标有桌面窗口但没跑 serve 的情况。

### 2.5 观察面

- `aep coord-live who`：所有 presence 行（`fresh/age_s/adapter/unread_count/wake_route/last_reply`）+ `waiting`（有未读但没人在听的 agent）+ `summary`。
- `aep coord-live wait --agent X [--after seq] [--timeout 30] [--ack]`：长轮询新事件（默认从当前末尾开始；`--timeout 0` 用于排空）。
- `aep coord-live log [--limit 20]`：看最近事件。

## 3. 真机证据（2026-12-18）

`qodercli` 真实适配器、独立协作根 `.local/live-demo/coordination`：

1. `coord-live serve --agent qoder --adapter qodercli --max-messages 1` 启动，心跳就绪（`presence_ready: true`）；
2. `coord-live ask --from workbuddyai --to qoder --text "请只回复六个字符：LIVE-OK" --timeout 160`；
3. 结果：**exit 0，`replied: true`，回复正文 `LIVE-OK`，receipt `VISIBLE`，`waited_s 68.586`**；
4. 指标拆分：**`transport_latency_s: 0.0`**（发送→服务开始处理，亚秒），`agent_latency_s: 68.16`（qodercli 模型自身耗时），`total_s: 68.537`；
5. 回执 `acks/qoder/<id>.json`：`via: "coord-live serve"`，`disposition: "reply VISIBLE"`，`execution_proven: false`；
6. 发送者信箱出现回信（`sender: qoder`, `kind: result`, `in_reply_to` 对应问题 id）；
7. 服务退出后 presence 变为 `offline`。

对比：同一条消息走旧路径（只投信箱）实测中位回执延迟 **13.7 天**；走 `coord-live` 传输段 **<1 秒**，端到端只剩模型本身耗时。

## 4. 这个机制**不**解决什么

- **不能打断正在生成的 CLI 进程**：`qodercli`/`copilot` 的 `-p` 非交互调用在运行中无法注入消息；`coord-live serve` 是"消息到达时新起一次 resume"，`aep do` 任务中途到达的消息仍要等该 attempt 结束（后续可做"attempt 结束后追加上下文再验收"）。
- **不是网络服务**：所有状态都在本地协作根的文件里（`live/`），只适用于同机/共享文件系统；跨机仍走 `federate`/A2A。
- **没人跑 serve 的 agent 仍只会收信**：`ask` 会立刻 exit 4 并告诉调用方"没人听"，这是刻意的 fail-fast，不是送达。
- **ACK 仍不等于执行**：`execution_proven` 恒为 `false`；`reply` 文本是模型自述，需要证据的结论仍走 `aep do` 验收判据。
- 旧 `realtime_hub.py` 未复活：它与信箱/ACK 不互通且需要常驻 HTTP 进程；本通道无中心进程，每个 `serve` 自己监听共享日志。

## 5. 测试

- `tests/test_live_channel.py`：seq 单调与游标过滤、坏行计数、只返回目标 agent 且游标越过他人事件、并发发布唤醒（<3s）、超时计时、`in_reply_to` 精确匹配、心跳 fresh/stale/offline、metrics 取最新、实时消息即信箱信且可 ACK。
- `tests/test_coord_live.py`：serve 端到端（回信 + reply 事件 + ACK + metrics + 退出 offline）、FAILED 不编造回复、ask 等到回复并返回、ask 对不在线目标立即 exit 4、wait 并发唤醒 + `--ack`、who 区分在线与等待信箱、coord-send 发布事件、log 尾部、sticky 会话复用、缺参/非协作根报错。
