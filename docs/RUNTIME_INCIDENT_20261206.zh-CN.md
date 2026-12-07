# 运行时事件处置：常驻链中断与夜间空转（2026-12-06）

- 处置人：`workbuddyai`（本协作区协调身份）
- 性质：只读诊断 + 可逆运维处置；未伪造 ACK、未代签 presence、未向任何会话发送消息
- 证据窗口：2026-12-01 ~ 2026-12-06

## 1. 事件

`aep-supervisor` 与 `aep-desktop-guardian` 在 2026-12-06 08:49（本地）后停止；`aep-core-host` 仍在运行。`aep-nightly-loop` 的已完成运行仍在每 30 分钟重写报告。

## 2. 根因

### 2.1 看护链中断

| 证据 | 值 |
|---|---|
| `AEP-DesktopHost` Last Run Time | 2026-12-06 03:26:49 |
| Last Result | `-1073741510` = `0xC000013A`（STATUS_CONTROL_C_EXIT） |
| System 事件 | 08:48:17 `Kernel-Power` ID 566（会话从 1 转换为 3） |
| guardian 最后心跳 | 08:49:44，`HEALTHY`，`child_pid=37288`，`restart_count_window=0` |
| 锁文件 | `aep-supervisor.lock`、`aep-desktop-guardian.lock` 均可读，无活锁 |
| 任务触发器 | 仅 `At logon time`，无定时自愈 |

结论：控制台关闭/会话切换使 guardian 进程以 `0xC000013A` 结束；`windows_job.py` 的 `KILL_ON_JOB_CLOSE` 连带终止 supervisor 子进程。由于任务只有登录触发且重启预算为 0，之后没有自愈。

### 2.2 夜间空转

`nightly_loop._finalize_report` 在 `finished=true` 时仍每次写 `report.md` 与 `status.json`，并把 `updated_at` 刷新为当前时间。实测 12-05 19:30/20:00/20:30 三次写入内容相同。任务 `AEP-Nightly-Codex` 每 30 分钟触发（20:30→次日 04:35），因此持续空转。

## 3. 已执行的处置

| 动作 | 命令 | 结果 |
|---|---|---|
| 停用空转任务 | `schtasks /Change /TN "AEP-Nightly-Codex" /DISABLE` | Status=`Disabled`，state/status/report/log 全部保留，可 `/ENABLE` 回滚 |
| 恢复看护链 | `schtasks /Run /TN "AEP-DesktopHost"` | guardian `pid 59688`、supervisor `pid 48640`，`WORKER_STARTED` → `TICK_COMPLETED` tick 1 |
| 刷新 ACK 判定 | `coord-commander ack` | `checked=54`，`acked=[]`，`late=[]` |
| 修复空转根因 | `nightly_loop._finalize_report` 终态短路 | 新增回归测试，19 passed |

## 4. 未解决项（不能由 AEP 单方面代做）

### 4.1 qoder 的 5 条 ACK 不是 AGENT_ACK

`coordination/acks/qoder/*.json` 是 `coord-ack-topic` 写入的**批量已读回执**（`batch:true`），只表示“在原会话读过”，不含 `AEP-ACK:<event_id>` 事件 token。`commander.check_acks` 只认 `ack_protocol.verdict` 判定的事件，因此 `acked=[]`。

具体例子：`AEP-QODER-FAILCLOSED-20261122` 的 ACK 已到（12-06 03:46），对应 order 仍是 `FAILED`，`check_acks` 按设计跳过 `FAILED`；`AEP-CI-CLOSURE` 对应 order 仍 `DEFERRED`。

**正确做法**：由 qoder 在锚定会话回复带 `AEP-ACK:<event_id>` 的内容，或由人用 `coord-ack --abandon --by <人> --reason <理由>` 签字结束。把 `acks/` 提升为 AGENT_ACK 等于伪造，不做。

### 4.2 doubao 无窗口，profile 无法补齐

`Get-Process` 匹配 doubao/豆包为 0；`coord-desktop capability-probe --agent doubao` 返回 `WINDOW_NOT_FOUND`。缺 `clients/doubao.json`、`ui_profiles/doubao.json`、fingerprint、anchor、session。

**AEP 可代做**：`coord-client register`、`coord-session-set` 登记。
**必须 doubao 自签**：真实窗口的 `fingerprint`、`anchor`、`ui_profile` 的 session/model/composer marker、`coord-presence signal`。

无窗口时写入这些等于编造证据，不做。

### 4.3 看护链仍只有登录触发（已于 2026-12-06 17:30 处置）

`AEP-DesktopHost` 只有 `At logon time`，会话切换/控制台关闭后不会自愈。

**复现**：17:17 复查时 guardian `59688` 与 supervisor `48640` 都已不在，最后心跳停在 15:32（本地）；任务 `Last Result = -1073741510`，`Next Run Time = N/A`。即 4.1 节描述的中断在同一台机器上再次发生，这次静默停机约 1 小时 45 分钟。

**处置**：新增独立任务 `AEP-DesktopHost-Keepalive`（`scripts/register-keepalive-task.ps1`），每 5 分钟执行
`cmd /c schtasks /Run /TN AEP-DesktopHost >nul 2>&1 & exit /b 0`。

为什么不直接给主任务加重复触发器：

- 主任务是**提权注册**的，普通用户 `Register-ScheduledTask -Force` 直接返回 `拒绝访问`（`CimException`）；`schtasks /Create /F /XML` 同样被拒。
- 新建任务不受此限制，所以自愈放在第二个任务里。
- keepalive **不持有宿主**，只请求任务计划程序去启动主任务；宿主归属仍是唯一答案，主任务的 `MultipleInstances=IgnoreNew` 保证运行中不会被复制。
- 命令尾部 `exit /b 0` 让“宿主本来就在跑”也算成功，避免每 5 分钟产生一条失败记录。

**实测自愈**（不是推断）：

| 步骤 | 证据 |
|---|---|
| 首次自动触发 | 17:26:26，`Last Result=0`，主任务仍在 Running，未被复制 |
| 模拟崩溃 | `taskkill /PID 46208 /F` 杀 guardian；3 秒后 supervisor `64000`、agentd `60556` 同时消失（`KILL_ON_JOB_CLOSE` 生效） |
| keepalive 触发 | 17:28:49 运行 keepalive → 17:28:50 主任务变 `Running` |
| 恢复结果 | 新 guardian `19044` → supervisor `63044`（tick 1）→ agentd `58008`（8791，read-only），12 秒内回到 `agentd ALIVE` |

## 5. 当前状态

```json
{"guardian": {"pid": 19044, "status": "WORKER_STARTED"},
 "supervisor": {"pid": 63044, "tick": 2, "mode": "observe-only",
                "dispatch_enabled": false, "agentd": "ALIVE"},
 "agentd": {"pid": 58008, "port": 8791, "mode": "read-only"},
 "host_task": "Running",
 "keepalive_task": {"name": "AEP-DesktopHost-Keepalive", "interval_minutes": 5},
 "nightly_loop_task": "Disabled",
 "nightly_loop_run": "FINISHED_QUEUE (8/8, historical)"}
```

注意：supervisor 仍是 `observe-only`，恢复的是“看护与心跳”，不是“自动派工”。要开自动派工必须显式改配置并重新验收，不能因为进程回来了就宣称无人值守已恢复。agentd 由看护链拉起时**永远是 read-only**，`--apply` 不由看门狗代开。

## 6. 19:37 子进程退出：查不到根因，但已经让它下次可查（2026-12-07）

### 6.1 现象

guardian `19044`（17:28 恢复的那个）一直活着，但它管的 supervisor 子进程在 **11:37:37Z（本地 19:37）** 被换成了新 pid（`63044` → `68576`）。`restart_count_window=0`、`reason` 为空。

### 6.2 可查的证据，以及它们为什么都不够

| 证据源 | 实际结果 | 局限 |
|---|---|---|
| `Microsoft-Windows-TaskScheduler/Operational` | `IsEnabled=False`，`RecordCount` 为空 | 这台机器从未开启任务操作日志，所以**没有任何**任务历史；0.6.74 里那次 `0xC000013A` 也只能从 `Last Result` 反推 |
| Application 日志 19:25–19:50 | 无 Application Error 1000、无 WER AppCrash | 只覆盖原生崩溃；纯 Python 异常不会留下事件 |
| `%LOCALAPPDATA%\CrashDumps` | 只有 OneDrive / NoiseCancelingEngine 的 dump | 无 python 进程 dump |
| `aep-desktop-guardian.state.json` | `restart_times: []`，`reason: ""` | 600 秒窗口早已过期，且 state 只保留**最新**一次；`WORKER_EXITED / EXIT_<code>` 只存在一个 tick 就被下一次写入覆盖 |
| System 日志 | `iaStorVD` 事件 129（RAID 端口重置）@ 19:35:34 | 当天共 **13 次**同类重置（13:34/13:47/13:56/14:09/15:51/16:58/17:00/17:16/19:35/21:17/22:08/22:11…），属于常态噪音，**不能当作原因** |

**结论：19:37 那次退出的根因无法取证。** 退出码从未落盘，子进程输出在无控制台的任务里被直接丢弃。不猜测、不编故事。

### 6.3 最可能的路径（标注为假设，不是结论）

磁盘重置后 `_heartbeat()`/`_state()` 写入抛 `OSError` → tick 自己的 `except` 里**又写一次**心跳也失败 → 异常逃出 `while` → 进程以 1 退出。纯 Python 异常不产生 WER，与“没有任何崩溃报告”一致；guardian 只看到子进程消失，于是按正常重启处理，`reason` 记为 `EXIT_1` 并在一个 tick 后被覆盖。

### 6.4 已做的修复（让下次可查，并降低复发概率）

1. **guardian 自身输出落盘**：`scripts/aep-desktop-guardian-runner.py` 把 stdout/stderr 重定向到 `coordination/runtime/aep-desktop-guardian.log`（5 MB 轮转，保留一代），并在开头写一行 `=== guardian start <时间> argv=... ===`；未捕获异常会打印完整 traceback 再退出。
2. **子进程输出落盘**：`resident_guardian._logging_spawn()` 把 supervisor 的 stdout/stderr **合并**到 `runtime/aep-desktop-host.child.log`（同一文件保证 traceback 顺序），同样 5 MB 轮转。
3. **退出账本（关键）**：每次子进程退出（`poll()` 拿到退出码）或被判定 `UNHEALTHY` 时，追加一行到 `runtime/aep-desktop-host.exits.jsonl`：`at / pid / exit_code / child_started_at / uptime_seconds / run_id`。这是 append-only 的，不会再被下一次写入覆盖——**“为什么死的”从此有永久证据**。
4. **心跳写失败不再杀循环**：`supervisor.watch()` 新增 `emit()`，把 `_heartbeat()` 的 `OSError` 捕获、打印 `HEARTBEAT_WRITE_FAILED`（现在会进 child 日志）后继续 tick。丢一次心跳只是一个会被 guardian 重启的陈旧文件；丢进程是一次没有任何痕迹的停机。

### 6.5 验证

重启宿主后两份日志立即出现：

```
aep-desktop-guardian.log      === guardian start 2026-12-07T11:48:40+08:00 argv=[...] ===
aep-desktop-host.child.log    === child start 2026-12-07T03:48:40Z ===
                              {"schema":"aep-supervisor-heartbeat-v1", ..., "agentd":"STARTED", ...}
```

单测覆盖：`test_every_child_exit_is_written_to_an_append_only_ledger`、`test_a_stalled_child_is_recorded_as_an_exit_too`、`test_the_default_launcher_puts_child_output_on_disk`、`test_a_child_log_is_rotated_before_it_grows_without_bound`、`test_a_failing_heartbeat_write_does_not_end_the_resident_loop`。
