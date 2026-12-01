# 自治协调者演练证据（牵头：workbuddyai）

- 日期：2026-12-01
- 性质：**真实只读探测 + 隔离状态机故障注入**；不是真实投递，不是真实 ACK
- 复算命令：
  - `python -m agent_evolution_protocol coord-autonomous`（只读研判）
  - `python -m agent_evolution_protocol coord-autonomous --serve --max-ticks 2 --interval 0`（有界值守）
  - `python -m agent_evolution_protocol coord-autonomous-drill`（故障注入）

## 1. 真实环境探测（只读）

窗口探测（`Get-Process | MainWindowTitle`）发现：`Qoder`、`WorkBuddy`、`WorkBuddyAI`、`GitHub Copilot`、`LobeHub` 均在桌面上有窗口。

随后对每个候选执行 `coord-desktop capability-probe`（只读，不聚焦/不输入/不发送）：

| agent | UIA 树 | 关键字段 | 判定 |
|---|---|---|---|
| qoder | `TREE_TIMEOUT` / `TREE_OPAQUE`，ref_count=0 | composer=0, send=0 | 不可锚定 |
| workbuddy | `TREE_TIMEOUT` / `TREE_OPAQUE`，ref_count=0 | composer=0, send=0 | 不可锚定 |
| workbuddy_ai | `TREE_USABLE`，ref_count=152 | composer=1, send=0 | `SESSION_UNATTESTED` |
| github_copilot | 无 | `WINDOW_NOT_FOUND` | 不可锚定 |

WorkBuddyAI 完整状态：

```json
"window_resolution": {"status": "WINDOW_RESOLVED", "identity": "exe",
                      "anchor_status": "UNCONFIGURED", "anchored": false},
"target_window": {"id": "w-132874", "pid": 11560, "title": "WorkBuddy AI",
                  "process_instance": "windows-proc-v1:13440318107:5692589",
                  "accessible": true},
"status": "SESSION_UNATTESTED",
"reason": "TREE_USABLE_BUT_NO_MESSAGE_VISIBLE_ACK_OR_RESULT",
"next": "calibrate original-session markers and run a bounded driver only after a unique session attestation"
```

**结论：当前没有可真发的会话。** 唯一 UIA 树可用的客户端没有会话证明、没有锚点、没有 ACK/结果证据；按项目纪律不能往里打字。这不是工具缺失，是证据不足，必须 fail-closed。

## 2. 自治协调者真实只读研判

`coord-autonomous` 在真实 coordination 目录上输出：

```json
"judge": {"status": "HOLD",
          "blockers": ["NO_FRESH_PRESENCE", "NO_DEPOSITED_ORDER",
                       "UNVERIFIED_HANDOFF_LOOP"],
          "progress": {"fresh_online_agents": 0, "stale_seats_retained": 20,
                       "deposited_orders": 0, "acked_orders": 2,
                       "verified_loops": 0, "unverified_loops": 3}},
"decide": {"action": "hold", "will_write": false},
"act": {"status": "skipped", "dispatch_path": "none"},
"loop": {"verdict": "NOT_COMPLETE", "writes_performed": 0}
```

`--serve --max-ticks 2 --interval 0` 两拍均 HOLD，`ticks=2`、`stopped=MAX_TICKS`，无派工、无写入。

## 3. 故障注入演练（真实状态机，隔离目录）

`coord-autonomous-drill` 用真实 `autonomous_coordinator` 模块，派工函数被确定性账本替换（只为断言调用次数）；隔离临时目录，不碰生产账本。**18 项检查全 PASS：**

| 检查 | 结果 | 含义 |
|---|---|---|
| empty_holds / no_dispatch / no_writes | PASS | 空证据 → HOLD、零派工、零写入 |
| stale_blocks_dispatch / seats_retained / never_called_offline | PASS | stale 阻止派工但席位保留、不判离线 |
| ready_is_ready / dry_run_reports_only / no_dispatch | PASS | READY 时默认仍只报告 |
| apply_dispatches_once / flag_forwarded / reports_path | PASS | 授权后只调用一次派工路径 |
| write_without_closure_not_complete | PASS | 写成功不等于闭环完成 |
| failed_dispatch_recorded / not_retried / no_replay_reason | PASS | 失败记录且同拍不重放 |
| closure_completes_loop | PASS | 只有复核闭环成立才 COMPLETE |
| no_self_written_files | PASS | 模块自己不写任何 ACK/VERIFIED 文件 |

观察值摘录：

```json
"empty":  {"judge":"HOLD", "blockers":["NO_FRESH_PRESENCE","NO_DEPOSITED_ORDER"]},
"stale":  {"judge":"HOLD", "blockers":["NO_FRESH_PRESENCE"]},
"ready_dry": {"decide":"report_only"},
"apply":  {"act":"ok", "loop":"NOT_COMPLETE"},
"failure":{"act":"failed", "reason":"DISPATCH_FAILED_NO_RETRY"}
```

## 4. 边界声明

- 本次演练**没有**向任何桌面客户端发送消息，`agent_ack=false`、`message_visible=false`、`delivery_verified=false`。
- 演练中的 ACK/闭环字段来自隔离夹具或确定性账本，**不是任何厂商 agent 的真实确认**。
- 真实 dry-run 的 HOLD 是诚实结论：当前 20 个席位全部 stale、3 个交接环未验证，不具备真发条件。
- 要进入真实投递，必须先完成唯一原会话证明（calibrate/attest），再由在线 agent 自己签发 ACK。

## 5. 结论与下一步

协调者已经能做到“不会骗人的值班人”：会研判、会停手、会在授权时单次派工、会复核闭环、失败不重放。

下一步不是继续加协议，而是消除 `NO_FRESH_PRESENCE` 这个真实阻塞：为 WorkBuddyAI 建立唯一原会话锚点，再跑一次**真实投递 + 回读 + 对方 ACK** 的最小闭环；在那之前所有演练结果都只能作为状态机证据。
