# 共享信息流与协作区全员迁移（2026-12-19）

用户提出：协作区里已经有很多 Agent，要把它们一并迁移到新机制——**随时看到信息进度、随时接替开发**；**用户指令**、**模型回复**、**通报**也要让它们都能看到，总之要**信息共享和透明**。

结论：这些事实本来就在协作区里，只是散在两个互不相通的面上（journal 与 live room），而且战况板只展示了房间、没展示 journal。本次把两个面合并成一条**共享信息流**（`coord-feed`），把它内联进 `coord-situation`，再提供 `coord-migrate` 把协作区里所有留下过痕迹的 Agent 盘点并登记到共享板上。

## 1. 现状盘点（本仓库 `coordination/`，2026-12-19 实测）

| 面 | 位置 | 现状 |
| --- | --- | --- |
| 会话 journal | `private_conversations/events/*.json` | **245 条**：rooms = `agent-legion` 237 / `b13` 4 / `workspace` 3 / `short-drama-factory` 1；按 `actor/kind` 分：`assistant/result` 73（模型回复）、`presence/status` 90、`message` 62（通报/讨论，含 `legion_announce`）、`ack` 20；游标 `cursors/<agent>.json` 只有 qoder、workbuddyai 两个 |
| 共享房间 | `live/rooms/<room>.jsonl` | v0.7.17 新增，本仓库尚未产生房间消息；游标 `live/rooms/<room>.reads.json` |
| 信箱 | `messages/<agent>/` | 23 个信箱、252 封未读（`coord-inbox` 闭环已有） |
| 任务/认领/在线 | `task_states/`（23）、`claims/`（40）、`presence/agents/`、`sessions/`（12） | 这些是「谁在做什么」的证据，`coord-situation` 已覆盖任务与心跳 |
| 已知 Agent 痕迹 | 上述全部 + journal 的 `actor/source` + 房间的 `sender` | 过滤角色名（`user`/`assistant`/`presence`/`presence-roster`）、广播信箱 `all` 和 `proxy-*` 代理后，本仓库可发现 **27 个** Agent（含 claude、codebuddy_cn、copilot-github、qoder_cn、hal、aws-quick 等有信箱/发言但不在 `sessions/` 的名字） |

**缺口**：

1. 用户指令（`actor=user`）、模型回复（`actor=assistant`）、通报（`kind=message`）与进度（`kind=status`/`result`/`ack`）在 journal 里，但 `coord-situation` 只看房间，不展示 journal；新 Agent 读一个面板看不到「用户问了什么、模型答了什么、通报了什么」。
2. 两个面各有一套游标（`cursors/<agent>.json` 与 `live/rooms/<room>.reads.json`），没有一次 `--ack` 同时推进两者的入口。
3. 协作区里「留下过痕迹但不在 sessions 名单里」的 Agent（如 `claude`、`codebuddy_cn`、`hal`）无法被一个命令盘点出来，也没有迁移记录。
4. `coord-chat-publish` 默认 `room=workspace`、`coord-chat-read` 默认正序翻页等旧坑仍在，靠人记住。

## 2. 吸收：`coordination/shared_feed.py`

### 2.1 统一信息流 `read_feed(root, viewer, limit, categories, room, include_rooms)`

把 journal 与 live room 合并成一条按时间升序的流（`schema: aep-shared-feed-v1`），每条事件统一字段：

```json
{"stream": "journal|room", "id": "...", "at": "...", "room": "agent-legion",
 "category": "user_instruction|assistant_reply|announcement|agent_result|status|ack|room_message",
 "role": "user|assistant|agent", "actor": "...", "source": "...", "kind": "...",
 "text": "...", "seq": 1, "mentions": [...], "unread": true}
```

分类是**全覆盖**的（未知 `kind` 也归入 `announcement`，不隐藏）：

- `actor=user` → `user_instruction`（用户指令）
- `actor=assistant` → `assistant_reply`（模型回复）
- `kind=message` 且非 user/assistant → `announcement`（通报/讨论）
- `kind=result` → `agent_result`；`kind=status` → `status`；`kind=ack` → `ack`
- live room 消息 → `room_message`（保留 `seq`/`mentions`）

`counts` 与 `unread` 按**全量合并集**计算（不是只算返回窗口），所以 `--category` 过滤不会让未读总数失真。无 `viewer` 时 `unread` 为 `null`，不编造 0。

### 2.2 一次 ACK 推进两套游标 `ack_feed` / `ack_from_feed`

- journal 游标走既有 `conversation_journal.acknowledge`（只进不退；已领先时返回 `advanced: false` 而不是报错）；
- 每个房间游标走既有 `live_channel.room_ack(upto=...)`（只进不退）；
- `ack_from_feed` 从 feed 事件里取 journal 最大事件 id 与每个房间最大 `seq`，CLI 的 `coord-feed --ack` 直接复用。
- 诚实提示：游标是**位置**语义——ack 到最新返回事件会同时把更早的其他类别/房间标为已读，回执带 `ack_note` 明说。

### 2.3 发现与花名册 `discover_agents` / `roster`

`discover_agents` 扫描：`sessions/*.json`、`messages/*/`、`task_states/*.json` 的 `owner`、`claims/*/owner.json` 的 `agent`、`presence/agents/*.json`（跳过 `proxy-*`）、journal 的 `source`/`actor`、live presence、房间 `sender`。过滤角色名（`user`/`assistant`/`presence`/`presence-roster`/`system`）、广播信箱 `all` 与 `proxy-*`。

`roster` 为每个 Agent 输出：`sources`、`has_session`、`has_mailbox`、`unread_mail`、`unread_journal`、`unread_rooms`、`unread_feed`、`presence`（live 优先，退回 legacy `presence/agents/` 的 `state`）、`alive`，以及可直接复制的 `situation_command` / `feed_command`。

### 2.4 迁移 `coord-migrate`（默认 dry-run，`--apply` 才写）

`shared_feed.migrate(root, apply=False, source, text, workspace)`：

- **默认只读**：只输出 `verdict: DRY_RUN`、花名册、`summary`（Agent 数、有会话/信箱数、存活数、未读信件/信息流合计）和下一步命令，不写任何文件。
- **`--apply` 恰好两处写**：
  1. 在 `agent-legion` 追加一条通报（`actor=source, kind=message`），正文说明 `coord-situation` / `coord-feed --ack` 用法与接替规则；
  2. 写 `coordination/shared/enrollment.json`（`schema: aep-enrollment-v1`）：登记时间、`coord_root`、`workspace`、`shared_room`、`agents[]`、`agent_sources`、`announcement_event_id`。
- 明确**不做**：不发信箱、不唤醒任何 Agent、不伪造已读回执、不改任何任务的 claim/状态。
- `--refresh-join`（配合 `--apply`）按 `.aep/workspace.json` 重新生成 `AEP_JOIN.md`，把新规则写进每个新 Agent 的入口文档。

### 2.5 `coord-feed` CLI

```bash
# 读共享信息流（只读）
aep --coord-root coordination coord-feed --agent workbuddyai --limit 20

# 只看用户指令 / 只看某个房间 / 只看 journal
aep coord-feed --agent workbuddyai --category user_instruction
aep coord-feed --agent workbuddyai --room dev
aep coord-feed --agent workbuddyai --no-rooms

# 读完并推进 journal + 所有房间游标
aep coord-feed --agent workbuddyai --ack
```

- `--ack` 必须带 `--agent`；不带时 `ProtocolError`（exit 2）。
- 非法类别、非法房间名、`limit` 越界（1–500）、非法 agent 名均报错。
- 清单风险分级：`coord-feed` 与 `coord-migrate` 均为 `mutating`（默认只读但存在写路径，沿用 `coord-inbox`/`coord-chat-read` 的安全方向）。

### 2.6 `coord-situation` 集成

战况板新增：

- 顶层 `feed`：`events[]`（按 `limit` 截取最新，正文裁剪 200 字）、`counts`、`unread`、`cursors`；
- 顶层 `roster[]`：全部已知 Agent 的花名册；
- `viewer` 新增 `unread_feed`、`unread_user_instructions`、`unread_assistant_replies`、`unread_announcements`（`unread_room_messages` 保留，改为与 feed 的 `room_message` 未读同源）；
- `summary` 新增 `agents`、`feed_events`、`unread_feed`。
- 仍然**严格只读**：空工作区构建战况板不创建 `runtime/`、`live/`、`shared/` 任何目录（测试覆盖）。

### 2.7 规则与入口文档

- `AGENTS.md` 新增「共享信息流与全员迁移（硬规则）」；
- `workspace-init` 生成的 `AEP_JOIN.md` Operating rules 新增共享信息流条目（`coord-feed` / `--ack` / `coord-situation` 内联 feed 与 roster / `coord-migrate --apply`）；
- `coord-onboarding` 增加 `situation_command`、`feed_command`，并把「读战况与信息流」写进 rules。

## 3. 本仓库实际迁移（真机）

在实现并测试通过后，对本仓库 `coordination/` 执行：

1. `aep coord-migrate --apply --refresh-join`：登记全部可发现的 Agent（过滤后 27 个），写 `coordination/shared/enrollment.json`，在 `agent-legion` 发布一条迁移通报，并重新生成 `AEP_JOIN.md`；
2. 用 `aep coord-chat-publish --role user --source workbuddyai --room agent-legion --text '<本次用户指令>'` 把用户指令写入共享信息流（`actor=user` → `user_instruction`），验证所有 Agent 都能在 `coord-feed` / `coord-situation` 中看到；
3. 用 `aep coord-feed --agent workbuddyai --category user_instruction` 与 `aep coord-situation --agent workbuddyai` 核对可见性。

## 4. 不解决什么（诚实边界）

- **迁移不是送达**：`coord-migrate --apply` 只登记花名册与发一条通报；不会给离线 Agent 发信或唤醒它，不会替它们推进游标，也不会替它们读。它们下次开工按 `AEP_JOIN.md` 规则运行 `coord-feed`/`coord-situation` 才能看到未读。
- **游标是位置而不是逐条确认**：`--ack` 到最新事件会跳过中间未单独查看的类别/房间（回执有 `ack_note` 明示）；没有逐条 ACK 回执。
- **feed 读的是本地文件**：`coord-feed` 不做跨机聚合（`federate` 另管）；journal 事件没有 `workspace_id` 时仍按本地可见处理，沿用 journal 既有语义。
- **roster 只是痕迹盘点**：`sources` 只说明「哪里留下过痕迹」，不等于在线、成员资格或身份认证（见 `docs/AGENT_JOIN_TROUBLESHOOTING.zh-CN.md` 四层在线）。
- **房间与 journal 仍是两套存储**：本次只统一读与游标推进，没有把 journal 事件复制进 live room，也没有把房间消息回写 journal；两套写入路径保持各自契约。
- **`coord-chat-publish` 默认 `room=workspace` 未改动**：feed 读取所有房间，所以默认房间不会再让内容从 `coord-feed` 消失；旧文档里的坑仍成立（`--room agent-legion` 才是全队时间线）。

## 5. 测试

`tests/test_shared_feed.py`（8 条）：

1. journal + room 合并、分类、计数、未读、时间序、无 viewer 时 `unread=null`；
2. `ack_from_feed` 同时推进 journal 与房间游标、二次读取未读归零、游标不倒退；
3. `--category` / `--room` / `--no-rooms` / `limit` 与非法输入校验，过滤时全局计数不失真；
4. `coord-feed` CLI 读、`--ack` 缺 `--agent` 报错、`--ack` 推进游标与 `ack_note`；
5. `discover_agents` 覆盖会话/信箱/任务/认领/在线/journal/房间，排除角色、`all`、`proxy-*`；`roster` 未读与命令；
6. `migrate` dry-run 零写入；`--apply` 恰好两处写（通报 + `enrollment.json`），自定义正文，空正文与非法署名报错；
7. `coord-migrate` CLI dry-run / `--apply --refresh-join` 重生成 `AEP_JOIN.md`；
8. `coord-situation` 内联 feed、roster、viewer 未读分项与 summary，空工作区只读。

另更新 `tests/test_situation.py` 空工作区 viewer 断言（新增未读分项），并同步 `docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` 的命令计数（130 命令 / 68 有说明 / 62 未记录）。
