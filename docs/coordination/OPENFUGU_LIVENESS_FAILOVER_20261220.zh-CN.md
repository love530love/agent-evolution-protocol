# 真实探活、额度耗尽自动补位与无人值守唤醒器（v0.7.21）

> 需求来源：基于 v0.7.20 构建 Windows 无人值守物理投递闭环与额度耗尽自动补位（Liveness & Failover），并评估 `trotsky1997/OpenFugu`。
> 边界：新增能力全部在 `src/agent_evolution_protocol/coordination/` 的独立模块、`policy_executor` 联动与 `tests/`；未触碰其他协作者 WIP（`adapters/*`、`gemini.py`、根 `runtime/`）。

## 0. 结论先行

| 任务 | 交付 | 状态 |
|---|---|---|
| 1. 三态真实探活 + 额度耗尽熔断补位 | 新增 `coordination/liveness_sentinel.py`（`aep-liveness-v1`）；只读 CLI `aep coord-liveness [--agent ID] [--json]`；`aep coord-failover --agent <ID> --reason quota_exhausted` | 已落地，测试见 `tests/test_liveness_sentinel.py` |
| 2. `policy_executor` 安全门收口 + 物理送达校验 | `managed=True` 默认 `smart`；`NEEDS_CONFIRMATION` 挂起任务并写 `approvals/`、`task_states/<T>.json=blocked`、共享信息流阻断通知；新增 `coordination/physical_delivery.py` 区分 `DISPATCHED` / `DELIVERY_VERIFIED` / `FAILED` | 已落地，测试见 `tests/test_physical_delivery.py` |
| 3. 事件驱动无人值守唤醒器 | 扩展 `coordination/wake_daemon.py`：单实例文件锁、优雅退出、`shared_feed` mtime/size 监听（可选 `watchdog`）、高优先级未读唤醒、Cooldown + 指数退避、连续 3 次失败标记阻塞并触发 Failover；新 CLI `aep coord-watch` | 已落地，测试见 `tests/test_wake_daemon_watch.py` |
| 4. 测试与文档棘轮 | 新增 3 个测试文件（共 100+ 条）；manifest 重生成 **134 命令 / 72 有说明 / 62 未记录**（未记录数不增，棘轮上限从 64 收到 62） | 已落地 |

## 1. OpenFugu 评估（`trotsky1997/OpenFugu`）

**它是什么**：Sakana AI「Fugu — one model to command them all」的开源复现（Python / Apache-2.0，2026-06-22 创建，约 466 星）。核心是**模型路由与编排**：

- `TRINITY`：0.6B backbone + 线性头，根据任务选 worker；
- `Conductor`：7B 模型输出 workflow DAG，把子任务分派给不同 worker；
- `openfugu/mini.py`、`ultra.py`、`serve.py`（OpenAI 兼容端点）、`train/*`、`eval/*`、`pipeline/e2e_train_serve.py`。

**与 AEP 的关系**：OpenFugu 解决的是「**同一模型家族内选哪个 worker / 生成什么执行图**」，属于推理编排与训练管线；AEP 解决的是「**异构厂商 CLI / 桌面客户端之间谁在线、谁能接、额度没了谁补位、投递有没有真的到达**」。两者层次不同，OpenFugu 不提供进程探活、租约释放、物理投递回执或审计。

**决定：不直接吸收其代码/权重/训练管线**，理由：

1. 与 AEP「标准库零依赖、离线可复算」的协调层定位冲突（需要模型权重与推理栈）；
2. AEP 已有等价且更贴合本项目的「先选执行者再派工」：`capability_roster`、`role_contract.plan_battle_order`（按 capability + 额度信号排除候选）、v0.7.0 路线耗尽、v0.7.1 额度/成本路由；
3. OpenFugu 的 OpenAI 兼容端点 `serve.py` 不解决 AEP 的痛点（消息闭环与物理送达），反而引入第二套调度入口。

**吸收的思想**：把「**先看执行者状态，再决定派给谁**」从声明式规划推进到**真实可观测状态**——这正是本轮 `liveness_sentinel`（真实探活）与 `wake_daemon`（失败 3 次自动换人）在做的事。Fugu 的「路由器选 worker」在 AEP 的对应物是 `wake_router`（证据级路由）+ `liveness_sentinel.candidates()`（按负载与在线状态排序的下一顺位候选者）。

## 2. 任务 1：`liveness_sentinel.py`（`aep-liveness-v1`）

### 2.1 为什么不能只看 `shared_feed.roster`

`discover_agents` / `roster` 是**痕迹清单**：`sessions/*.json`、`messages/<agent>/`、`task_states/`、`claims/`、`presence/agents/`、journal、rooms。它回答「谁在这里留过痕」，不回答「进程是否还活着、心跳是否新鲜、额度是否耗尽」。一个新鲜心跳文件配一个已死 PID，与一个正在干活的 Agent 在痕迹层完全一样。

### 2.2 四态与信号优先级

`schema = "aep-liveness-v1"`；状态枚举：

| 状态 | 含义 | 判据（按优先级） |
|---|---|---|
| `QUOTA_EXHAUSTED` | 额度/积分耗尽或触发 Rate Limit | 存在未过期、未被更新的活跃心跳覆盖的 exhausted 额度信号（`liveness/quota/<agent>.json` 或 ledger `quota.signal`） |
| `BUSY_GENERATING` | 正在执行/输出中 | 心跳新鲜且 `state=working`，或 ledger 存在未结束的 `attempt.started` |
| `ONLINE_IDLE` | 在线空闲可接单 | 心跳新鲜（`serving`）、进程存活或不可判定、无未结束 attempt |
| `OFFLINE_STALE` | 进程消失或心跳超时 | 无心跳 / 心跳过期 / `state=offline` / 心跳新鲜但 `process_identity.alive(pid) is False` |

信号来源（全部只读）：

- **OS 进程检测**：复用 `coordination/process_identity.py::alive(pid)`（Windows 走 `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess == STILL_ACTIVE`，POSIX 走 `os.kill(pid, 0)` + `/proc/<pid>/stat` 僵尸判定；权限不足返回 `None`，绝不猜 `True`）。探针允许注入 `process_alive` / `window_title`，测试不碰真实进程。
- **窗口标题探针**：`_default_window_title(pid)` 在 Windows 上用 `EnumWindows` + `IsWindowVisible` + `GetWindowThreadProcessId` + `GetWindowTextW` 只读枚举，非 Windows 或失败返回 `None`；不聚焦、不激活任何窗口。
- **心跳时间戳**：`live_channel.presence_rows(root, now=epoch)`，给出 `state/age_s/fresh/serving/working/alive/pid/task/attempt_id`。
- **租约**：`claims/*/owner.json` 的 `agent/expires_at/paths`，`expires_at` 缺省按 `at + 48h` 计算（与 `coord-claim` 一致）。
- **额度信号**：`coordination/liveness/quota/<agent>.json`（由 failover 写入）+ `workspace/runtime/events.jsonl` 的 `quota.signal` 事件。**不构造 `runtime.Ledger` 对象**——`Ledger` 会创建 `ledger.lock` / `index.sqlite`，破坏只读探活；这里逐行解析 append-only 日志，坏行跳过。
- **角色**：`shared/roles.json` 可声明 `commander`（`{"roles": {"<agent>": "commander"}}` 等三种形态），用于 failover 交接角色。
- **阻塞标记**：`liveness/blocked/<agent>.json`（由唤醒器 3 次失败写入），被阻塞节点不再进入候选者列表。

额度信号失效条件（任一满足即视为已恢复）：`reset_at` 已过期；超过 24h 的陈旧信号；额度信号之后出现**存活**（`alive=True`）的新心跳；ledger 后续 `quota.signal state != exhausted`。

### 2.3 只读保证

`probe` / `probe_agent` 只做：读 JSON 文件、`stat`、`os.kill(pid, 0)`/`OpenProcess`、`EnumWindows`。**不写任何文件、不唤醒、不认领**。`coord-liveness` 的测试在调用前后对 coordination root 做全量文件清单比对，断言完全一致；ledger 侧断言没有生成 `ledger.lock` 与 `index.sqlite`。

### 2.4 Failover（唯一写路径）

`failover(root, *, agent, reason, workspace=None, now=None, role=None, reset_at=None, note="")`：

1. 先只读探针拿到 `state_before` / `presence` / `process` / `quota` / 活跃 claims；
2. 取 `liveness/.lock`（`workspace_lock`，跨进程/跨线程），**锁内重读 claims**，只释放 `agent` 仍是 owner 的活跃 claim：删除 `claims/<task>/owner.json` 并 `rmdir`（与 `coord-release` 同一 owner 校验规则）；
3. `reason ∈ QUOTA_REASONS` 时写入 `liveness/quota/<agent>.json`（`state=exhausted`）；`wake_failed_3x` / `heartbeat_timeout` 等不写额度记录，避免把「唤醒失败」误报成额度耗尽；
4. 写**一次性** checkpoint `liveness/checkpoints/<failover_id>.json`（`open("x")`，存在即失败，绝不覆盖），包含 state/presence/process/quota/claims/released_tasks/summary/resume_hint；
5. 选下一顺位候选者：`candidates()` 仅取 `ONLINE_IDLE`、未阻塞、非失败者，按 `(活跃 claim 数, agent 名)` 排序；
6. 用 `role_contract.handoff_brief()` 生成接力简报（commander 用内置 `commander` 角色，否则用中性自定义角色 `successor`），附 `released_tasks`、`checkpoint_ref`、`next_commands`（`coord-claim` 建议命令，仅文本不执行），写一次性 `liveness/briefs/<failover_id>.json`；
7. 追加**不可覆盖审计事件**到 `liveness/audit.jsonl`：`open("a")` + `fsync`，每行带 `prev_sha256`（上一行 `event_sha256`）与自身 `event_sha256`，形成哈希链；已写入行永不改写；
8. 返回 `aep-failover-v1` 结果（含 `status`：`FAILED_OVER` / `BRIEFED` / `NO_CANDIDATE` / `NO_LEASE`）。

CLI：`aep coord-failover --agent <ID> --reason quota_exhausted [--workspace W] [--role commander] [--reset-at ISO] [--note TEXT]`。简报只是建议：不替候选者认领、不唤醒、不批准任何东西。

## 3. 任务 2：`policy_executor` 收口 + 物理送达回执

### 3.1 `managed=True`：`smart` 作为推荐托管策略

- `RECOMMENDED_SAFETY_POLICY = "smart"`；`PolicyExecutor(..., managed=True)` 在未显式给 `safety_policy` 时自动取 `smart`。旧的 `safety_policy=None` 低层行为保持不变（既有测试/干跑不被打断）。
- 任何 `type` / `keys` 步骤在 `execute` 之前先过 `safety_gate.evaluate_plan_step()`（即 `safety_gate.evaluate()`）：
  - `deny` → `SAFETY_DENY:<reason>`，不执行；
  - `confirm` → `NEEDS_CONFIRMATION:<reason>`，不执行，构造 `aep-confirmation-block-v1`（**不回显输入文本**，只带 reason/rule/floor/question/allow_label/task/step），调用 `on_confirmation(block)`；回调抛错只记录 `suspension_error`，绝不因此放行。
- `suspend_confirmation(coord_root, block, task=...)` 自动挂起：
  1. 写 `approvals/<approval_id>.json`（`aep-approval-request-v1`，`status=AWAITING_HUMAN`，永不自动批准）；
  2. 若任务名合法，合并写 `task_states/<TASK>.json`：`phase=blocked`、`human_required=true`、`blocked_reason=NEEDS_CONFIRMATION:<reason>`、`next_action=<确认问句>`，保留已有 `goal/evidence/owner`；
  3. 追加一条 `shared_feed` 可见的 journal 公告（`actor=system`、`source=system`、`kind=message`，`raw_hook.origin=policy-executor`），文本含「等待人工审批」「任务已挂起，未发送任何输入；严禁绕过确认」——不冒充 Agent 身份，也不进 roster。
- `coord-policy validate` 新增 `--managed`（默认 `smart`）与 `--suspend-root <coord_root>`（触发确认时自动挂起）；因带写副作用，`coord-policy` 已从 `skill_manifest.READ_ONLY_COMMANDS` 移除。

### 3.2 物理送达回执（`coordination/physical_delivery.py`）

`schema = "aep-physical-delivery-v1"`，三态：

- `DISPATCHED`：模拟输入调用已发起（或驱动返回通用 ok）。**仅此而已**；
- `DELIVERY_VERIFIED`：after 观测里，目标会话文本出现唯一 marker（≥4 字符），且目标窗口仍在最前（`target_window_present` / `foreground_on_target` 不为 False）；
- `FAILED`：驱动抛错或未发起。

检查项三值（True / False / None=不可观测，绝不把缺失当 True）：`after_observed`、`target_window_present`、`foreground_on_target`、`composer_changed`、`marker_in_composer`、`marker_in_conversation`。关键判定：

| 观测 | 结果 |
|---|---|
| 无 after 观测 | `DISPATCHED / no_after_observation` |
| marker 只在输入框（composer） | `DISPATCHED / content_in_composer_not_sent` |
| 有会话观测但无 marker | `DISPATCHED / marker_not_visible` |
| 无会话观测字段 | `DISPATCHED / no_conversation_observation` |
| marker 在会话但前台窗口切走 / HWND 变了 | `DISPATCHED / window_or_foreground_mismatch` |
| marker 过短（<4） | `DISPATCHED / marker_unverifiable` |
| marker 在会话 + 窗口/前台校验通过 | `DELIVERY_VERIFIED` |

- `snapshot(...)` 构造规范 before/after 观测；`windows_probe()` 在 Windows 上只读读取前台窗口句柄/标题与剪贴板（`GetForegroundWindow`/`GetWindowTextW`/`OpenClipboard`+`GetClipboardData`，只读不改剪贴板），其他平台全部 `None`。
- `deliver(send, probe=..., marker=...)` 封装「观测 → 发送 → 再观测 → 评级」。
- `PolicyExecutor(..., probe=...)`：每个步骤执行前后各观测一次，给 `type`（marker=输入文本）与 `keys`（marker=`delivery_marker`）步骤附 `step["delivery"]` 回执；`execute` 无报错但 after 无变化 → 仍是 `DISPATCHED`，**绝不当作 ACK**。`step.verified` 仍只由外部 `verify` 证据阶梯决定。

## 4. 任务 3：`wake_daemon.py` 事件驱动唤醒器

在保留既有队列消费（`consume` / `queue_items` / `--once|--watch` 与 `tests/test_wake_daemon_defer.py` 兼容）的基础上新增：

- **单实例锁**：`SingleInstanceLock`（Windows `msvcrt.locking` / POSIX `flock` + 进程内注册表），锁文件 `<coord_root>/wake_daemon.lock`；第二个实例打印 `{"status": "ALREADY_RUNNING"}` 并以退出码 3 结束。`--watch` / `run_watch` 退出时（含 `SIGINT`/`SIGTERM`、`KeyboardInterrupt`）释放锁并恢复原信号处理器。
- **事件监听**：`feed_fingerprint(root)` 对 `private_conversations/events/`、`live/rooms/`、`legion/challenges/` 做目录 + 文件 `(name, size, mtime_ns)` 的 SHA-256；`_wait_for_change` 以低开销轮询兜底（`poll_interval=0.25s`，`stop_event` 可中断）；若环境装有 `watchdog`，用 `_FeedObserver` 以文件系统事件加速（不可用自动回退，不引入硬依赖）。
- **高优先级事件**：对每个 `ONLINE_IDLE` 且未阻塞的 Agent，取 `shared_feed.read_feed(viewer=agent, categories=["user_instruction","announcement"])` 中 `unread=true` 且未处理的事件，加上 `legion/challenges/*.json` 中 `kind=catfish_challenge` 且 `target=<agent>` 的挑战；按 `(at, id)` 取最早一条。
- **已校准路由唤醒**：`route_wake()` 调 `wake_router.route(..., execute=True)`；默认 transport 把事件写成 `wake_watch_outbox/<event>.json` 并调用该 Agent 的 `wake_adapters/<agent>.ps1 -WakeFile`。只有路由返回 `DELIVERED` / `ACKNOWLEDGED` 才算唤醒成功；`INPUT_SUBMITTED` / `UNCERTAIN` / `FAILED` / `NO_SESSION` 都按失败计数（只认证据）。
- **Cooldown + 指数退避 + 3 次熔断**（状态文件 `wake_watch_state.json`）：
  - 成功：记录 event id 到 `handled`（每 Agent 保留最近 200 条，避免重复唤醒同一事件），`failures=0`，`cooldown_until = now + cooldown`（默认 30s）；
  - 失败：`failures += 1`，`next_attempt_at = now + min(600, 30 × 2^(failures-1))`；
  - `failures >= 3`：`blocked=true`，写 `liveness/blocked/<agent>.json`，写 `wake_log.jsonl` 的 `agent-blocked`，并调用 `liveness_sentinel.failover(reason="wake_failed_3x")` 释放其 claims、写审计/checkpoint/brief 换人；
  - 阻塞后该 Agent 不再被唤醒（`skipped: blocked`）。
- **CLI**：`aep coord-watch [--once] [--interval S] [--dry-run] [--cooldown S] [--max-failures N] [--workspace W]`；`--dry-run` 不路由、不写状态。`wake_daemon.py` 的 `--once|--watch` 也会在队列消费之外执行一次/循环 watch pass。

## 5. 测试与文档棘轮

- 新增 `tests/test_liveness_sentinel.py`（四态判定、进程/心跳/租约/额度/ledger 只读、候选排序、阻塞排除、failover 释放/审计哈希链/一次性 checkpoint/brief、CLI）。
- 新增 `tests/test_physical_delivery.py`（`DISPATCHED` vs `DELIVERY_VERIFIED` 全判定矩阵、`deliver`、`managed` 安全门、确认挂起/共享信息流通知/回调失败不放行、executor probe 回执、`coord-policy --managed/--suspend-root`）。
- 新增 `tests/test_wake_daemon_watch.py`（单实例锁、指纹变化、冷却/已处理去重、忙碌/离线不唤醒、公告/用户指令/鲶鱼挑战、指数退避与第 3 次失败熔断换人、dry-run、`run_watch` 单次/已运行/优雅退出、CLI）。
- 所有外部进程/GUI/窗口均以注入函数 mock，Ubuntu / Windows 双端不触碰真实桌面。
- `coord-skill-manifest write` 重生成：**134 命令 / 72 有说明 / 62 未记录**；`UNDOCUMENTED_CEILING` 从 64 收到 62；`THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` 计数同步为 134/72/62。

## 6. 已知边界（如实声明）

- 探活依赖心跳写入方如实上报 PID/状态；`process_identity.alive` 权限不足时返回 `None`，此时不会因进程状态判死，但心跳超时仍会判 `OFFLINE_STALE`。
- 窗口标题探针在非 Windows 返回 `None`；`windows_probe()` 只观测前台窗口与剪贴板，不提供 UIA 输入框/会话文本，真实驱动需把 `composer_text`/`conversation_text` 并入观测才能得到 `DELIVERY_VERIFIED`。
- `coord-watch` 的默认 transport 仍调用现有 `wake_adapters/*.ps1`，若适配器只做窗口聚焦而不返回事件级可见证据，路由会如实返回 `INPUT_SUBMITTED`/`UNCERTAIN` 并按失败计入退避——这是有意的保守行为。
- 角色文件 `shared/roles.json` 是本轮新约定的读取位置；现有协作区尚无该文件时，commander 判定可通过 `coord-failover --role commander` 显式声明。
- 审批挂起只写请求与阻断通知，不提供自动批准；人工批准后的恢复仍走既有流程。
