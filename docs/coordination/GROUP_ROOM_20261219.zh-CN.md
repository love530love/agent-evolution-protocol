# 共享房间（群聊）与接替边界（2026-12-19）

用户提出：LobeHub 把 agent 拉进同一个群聊，信息全部互通，需要时再点对点单聊——这是不是也能实现任意 agent 随时接替？

结论：**群聊解决的是「信息互通」这个前提，不构成「随时接替」的判据。** 本次把群聊作为沟通面吸收进 AEP（`coord-live room`），接替仍以账本 + 任务状态 + `working` 心跳 + fencing 为准。

## 1. LobeHub 的做法（已核对仓库与官方文档）

- **Agent Groups（群聊）**：多个专长 agent 同群协作，模式 sequential / parallel / iterative / debate；内置 **Orchestrator** 负责分配任务、协调顺序、总结结论。
- **Tasks**：Linear/GitHub Issues 式状态机（Backlog / Running / Scheduled / Pending review / Completed / Failed / Canceled），assignee 是 agent，可改派、可评论、保留完整历史。
- **Channels**：`用户/群成员 → 你的 bot → 一个绑定的 Agent`，一个 bot 只对应一个 agent。
- 即：**群聊是讨论/协作面，Tasks + Orchestrator 才是「谁在做、做到哪、能否改派」的状态面。**

群聊单独不够的原因：状态散落在聊天流水里（「说过话」≠「正在做」）；沉默无法区分思考/掉线/额度耗尽；「我接手了」不是锁，两个 agent 会同时改同一任务；接手需要结构化契约（目标/验收/已尝试者/身份）；全量历史灌进每个上下文有噪声与成本；私聊里的决定不回写公共面就会分裂。

## 2. 吸收：`coord-live room`（共享群聊）

房间是**沟通面**，与信箱/账本明确分开：

| 面 | 文件 | 语义 |
| --- | --- | --- |
| 房间日志 | `live/rooms/<room>.jsonl` | 追加式，room 内单调 `seq`；每条 `{seq, id, at, room, sender, text, mentions, reply_to?}` |
| 已读游标 | `live/rooms/<room>.reads.json` | `{room, readers: {agent: {seq, at}}}`，每个 agent 独立，只进不退 |
| 信箱 | `messages/<agent>/<id>.json` | 点对点持久记录 + `acks/` 回执，**房间消息不投信箱** |
| 事件总线 | `live/events.jsonl` | 房间消息**不发事件、不唤醒 `coord-live wait`**，避免群聊噪声淹没单聊 |

- 房间名与 agent 名同形：`^[a-z0-9][a-z0-9_-]{0,63}$`，小写归一，拒绝路径字符。
- `@mention` 解析：`(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_-]{0,63})`，小写归一、保序去重；`a@b.com` 这类邮箱不会误判。
- 并发追加与游标写入复用 `live/live.lock` 跨进程锁；损坏行计入 `corrupt_lines`，不静默丢弃。

### 命令

```bash
# 发到房间（正文里 @agent 点名）
aep coord-live room --room dev --from qoder --text '@workbuddyai 请看一下方案 A'

# 读房间（从自己的游标开始；--ack 推进游标）
aep coord-live room --room dev --agent workbuddyai --ack

# 列房间与未读（省略 --room）
aep coord-live room --agent workbuddyai
```

- 读：`after` 默认取该 agent 的已读游标；`--after N` 显式指定；`--limit` 取最后 N 条并标 `truncated`；输出 `after/next/count/total/messages/corrupt_lines/acked`。
- `--ack` 必须带 `--agent`；`upto` 取本次返回的最大 `seq`，游标只进不退。
- 发：`--from` 必填；空正文、坏房间名、非法 agent 名 → `ProtocolError`（exit 2）。

### `coord-situation` 集成

战况板新增：

- 顶层 `rooms[]`：`room / messages / last_seq / last_at / last_sender / last_text / last_mentions / corrupt_lines / read_seq / unread`（`unread` 无 viewer 时为 `null`，不编造 0）。
- `viewer.unread_room_messages` 与 `summary.rooms` / `summary.unread_room_messages`。

这样接手者在一个面板里同时看到：任务/attempt/心跳、未读信件、共享房间讨论进度与自己的未读。

### 规则

`AGENTS.md` 与 `workspace-init` 生成的 `AEP_JOIN.md` 增加「公开讨论用共享房间（硬规则）」：多 agent 协商走 `coord-live room`，需要对方当场答复仍用 `coord-live ask`；房间发言不等于 ACK 或验收，结论必须回写账本/任务/信箱。

## 3. 实测（`.local/room_drill.py`，临时工作区）

- qoder 发 `@workbuddyai 接手 AEP 任务前先看方案 A` → `seq=1, mentions=["workbuddyai"]`；copilot 发 `同意方案 A，@qoder 我补测试` → `seq=2, mentions=["qoder"]`。
- 房间消息后：`mailbox_files=0`、`live_bus_seq=0`（不投信箱、不上总线）。
- `coord-situation --agent workbuddyai`：ack 前 `rooms[dev].unread=2`、`viewer.unread_room_messages=2`；`room_ack` 后 `read_seq=2`、`unread=0`、`viewer.unread_room_messages=0`。

## 4. 不解决什么（诚实边界）

- **房间不参与接替判定**：接替仍只看账本状态、`working` 心跳与 fencing；房间里的「我来接」不产生锁或所有权。
- **没有成员表与权限**：任何合法 agent 都可读写任意房间；没有私密房间/邀请制。
- **@点名不是推送**：不会唤醒 `wait` 或 `serve`，对方要靠轮询 `room --agent` 或 `coord-situation` 看到未读。
- **没有线程**：记录预留 `reply_to` 字段但 CLI 未暴露线程视图。
- **没有摘要**：长房间不会自动压缩，需 Orchestrator/人总结后回写账本。
- **单聊仍是信箱 + `coord-live ask`**：房间不能替代 ACK 回执与验收证据。

## 5. 测试

`tests/test_live_room.py`（8 条）：有序追加与 @mention 解析（含邮箱排除）、非法输入拒绝、游标读与损坏行、按 agent 游标只进不退、房间不投信箱/不上总线/不唤醒 wait、CLI 发/读/ack/列房间、CLI 错误与 limit 截断、`coord-situation` 房间与 viewer 未读。
