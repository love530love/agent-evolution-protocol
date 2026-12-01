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

## 5. 追加探测（同日 15:37 本地）：锚点为何建不起来

距首次探测约一小时后重新只读探测，WorkBuddyAI 的 UIA 树已从 `TREE_USABLE`（152 refs）退化为 `TREE_PARTIAL`（1 ref）、`composer_input_count=0`，树稳定性本身就不成立。逐条核查严格锚定的前置条件：

| 前置条件 | 实测 |
|---|---|
| 已登记原会话 fingerprint | `clients/fingerprints/` 只有 qoder / qoder_cn / workbuddy3，**无 workbuddy_ai** |
| 已登记 anchor 且未 stale | qoder / workbuddy3 的 anchor 为 `STALE`，qoder_cn 无窗口 |
| UIA3 足够树 | workbuddy_ai `TREE_PARTIAL`；qoder/workbuddy3 `TREE_OPAQUE`；qoder_cn `WINDOW_NOT_FOUND` |
| CDP 替代路由 | `coord-cdp scan` → `endpoints: []` |
| OCR 兜底找输入框 | `input_found=false`（虽 `ocr_used=true`） |
| 原会话 binding | 全部 `thread_id=""` |

结论：**没有任何路径能唯一锚定原会话**。因此没有建立锚点，没有发消息，没有伪造 fingerprint/attestation。此前建议的“先给 WorkBuddyAI 建立唯一原会话锚点”在当前树状态下不可执行——需要先由该客户端自身打开 debug/可访问性接口或提供稳定树，这不是 AEP 单方面能完成的。

据此新增 `coordination.session_readiness` 与 `aep coord-session-readiness`：把上述前置条件固化为只读判定，逐 agent 列出 `missing`（如 `FINGERPRINT_MISSING`、`ANCHOR_STALE`、`SESSION_NOT_BOUND`）。自治研判已接入：无锚点就绪 agent 时增加 `NO_ANCHOR_READY_AGENT` blocker，`--apply` 也不会派工。`READY` 只表示静态前置齐备，仍不是投递/ACK 声明。

真实 `coord-autonomous` 输出现为：

```json
"blockers": ["NO_FRESH_PRESENCE", "NO_DEPOSITED_ORDER",
             "NO_ANCHOR_READY_AGENT", "UNVERIFIED_HANDOFF_LOOP"],
"ready_agents": []
```

## 6. 锚点攻坚结果（同日 20:55 本地）

在 WorkBuddyAI 上实际完成了两步登记（写的是 AEP 自己的 `clients/` 登记目录，不触碰会话）：

```json
{"agent":"workbuddy_ai","session_marker":"协作唤醒机制","model_marker":"Hy4 flash",
 "fingerprint":"a2c5c96ffe0484e1278931a01f26a0bf4caea9c56aa9282d085a4396a86c8a61",
 "exe":"D:\\Programs\\WorkBuddyAI\\WorkBuddyAI.exe","pid":11560}
```

`coord-client anchor` 同步记录了 `pid=11560`、`session_id=协作唤醒机制`。

但严格路线在标定这一步被物理挡住：

```json
{"action":"calibrate","status":"CALIBRATION_NOT_READY",
 "reason":"ATTESTATION_TREE_TOO_SMALL","profile_written":false}
```

实测对比同一窗口：`pywinauto`（uia3 使用的后端）读到 **9 个元素且全无名称**；`agent_desktop` MCP 的 .NET UIA 读到 **152 refs、1 个输入框**。`coord-a11y status` 显示 `screen_reader=true`、目标与执行器均为 `standard`、`drivable=true`，所以不是权限或系统开关问题，而是 pywinauto 对 Electron 的树覆盖不足。项目规范明确 OCR/CDP 不能替代严格证明，因此**没有放宽门槛、没有换实现蒙混过关**。

可用的替代路线经实测成立：

```json
{"mode":"capture","status":"transcript-captured","transcript_chars":969,
 "session_marker":"协作唤醒机制","session_marker_seen":true,
 "input_found":false,"task_delivered":false,"agent_accepted":false}
```

前台 OCR 明确看到了原会话标记，且 `task_delivered=false` / `agent_accepted=false`——只读，没有发送。后台 `observe --ocr` 仍返回 `BACKGROUND_CAPTURE_UNVERIFIED`，这是既有的安全门，不放宽。

据此把 `session_readiness` 升级为双路线判定：

| 字段 | WorkBuddyAI 实测 |
|---|---|
| `strict_route` | `UNSUPPORTED_OCR_ONLY` |
| `ocr_route` | `AVAILABLE_NON_STRICT` |
| `has_fingerprint` | `true`（本轮新增） |
| 仍缺 | `SESSION_NOT_BOUND`、`PRESENCE_NOT_FRESH`、`ATTESTATION_MISSING` |

含义：WorkBuddyAI 可以做**非严格**的 OCR 投递，但不能作为严格闭环主体；`READY` 仍要求严格路线齐备。

## 7. 真实投递尝试：自指死锁（同日 21:52 本地）

用户选择“发一条无害测试消息”，于是执行真实投递尝试：

1. 生成事件 `EVT-83AD81AD02`，消息明确标注 `[AEP-TEST]`，并说明“收到请忽略”。
2. 只读预检 `delivery_preflight.preflight` 返回 `DEFERRED`：`TRANSCRIPT_UNREADABLE`、`INPUT_NOT_FOUND`、`INPUT_REGION_MISSING`、`ACTIVITY_UNKNOWN`。
3. 将 WorkBuddyAI 窗口前台化后重新观察：`ocr_skipped_reason=""`（OCR 已执行）、`activity_state="busy"`、`busy_hits=["正在执行"]`、`ready_hits=["发送"]`、`input_found=false`。
4. 起后台守候脚本，每 4 秒轮询一次，要求 `input_found=true` 且 `state!=busy` 才发送一次。**27 次轮询全部 busy，0 次发送**，脚本按设计超时退出，没有硬发。

原因不是工具坏了，而是结构性自指死锁：

> 目标会话就是协调者（本 Agent）正在回复的会话。只要协调者在工作，该会话就处于“正在执行”，永远不会 `ready`。

换目标也未能绕开：

| 目标 | 结果 |
|---|---|
| WorkBuddyAI | `busy`（自指死锁） |
| Qoder | 前台化后仍 `busy`，`input_found=false` |
| WorkBuddy（国内版） | `LAUNCH_FORBIDDEN: no window for this agent`，注册 exe 与实际进程不匹配 |
| GitHub Copilot | 无可见窗口 |

据此新增 `aep coord-delivery-readiness --agent <name>`：把只读投递预检暴露成命令，派工前就能知道目标“现在能不能收”，而不是等 `commander` 发不出去才发现。该命令只读，`ui_input_performed=false`，`advisory_only=true`。

## 8. 结论与下一步

协调者已经能做到“不会骗人的值班人”：会研判、会停手、会在授权时单次派工、会复核闭环、失败不重放。

下一步不是继续加协议，而是消除两个真实阻塞：`NO_FRESH_PRESENCE` 与 `NO_ANCHOR_READY_AGENT`。追加探测已证明，锚点不是 AEP 单方面能建的——需要目标客户端提供稳定 UIA3 树或开放 debug/官方接口，并完成 fingerprint → anchor → calibrate → attestation 的逐项登记。在那之前所有结果都只能作为状态机证据；`coord-session-readiness` 会逐 agent 明确指出缺哪一项，避免把“看起来有窗口”误当成“可真发”。
