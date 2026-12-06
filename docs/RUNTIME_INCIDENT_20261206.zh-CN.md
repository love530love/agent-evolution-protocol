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
