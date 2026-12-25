# DEFECT-AEP-7303 / 7304 Supervisor 关闭韧性修复设计说明（独立修复分支）

- **分支**：`feature/defect-7303-7304-supervisor-shutdown`
- **基线**：`2da61bfca357f29fe364294a633fdd580e6e0c2c`（v0.7.29 `release: v0.7.29 read-only telemetry sampling and TimesFM 2.5 advisory`）
- **独立工作区**：`K:\PythonProjects5\AEP-fix-7303-7304`（独立 git worktree）
- **分支性质**：独立准备分支，用于设计评审与故障注入验收。**不改正在长跑的 v0.7.29 运行实例、不改 `AEP-v0729` worktree、不动主仓未提交 WIP（gemini adapter 等 4 个源码文件）、不合并、不 push、不打 tag、不改版本号、不发 Release。**
- **保持不动的硬约束**：`safety_gate`、30s 锁超时默认值（`DEFAULT_LOCK_TIMEOUT` / `state_lock` 默认）、`state/.lock` 锁粒度与 fsync 策略、锁层级顺序（`LockOrderViolation`）均不放宽、不移除、不删除锁文件、不清理历史 `.tmp`。

---

## 1. 证据链更新（2026-12-25 白天补充，已落盘归档）

1. **03:12Z 双链 traceback 实锤（原“高度可信推断”升级为 CONFIRMED）**：
   `.local/supervisor_sched_stdout.log`（17770 字节，sha256 前缀 `58dee3510e563f07`）尾部完整保留了 `During handling of the above exception, another exception occurred:` 双段异常链，行号证实：
   - 第一段：`cli.py:4204 coord_supervisor_cmd → coord_supervisor.py:884 run_supervisor → coord_supervisor.py:872 run → self._shutdown()`……（栈内同时可见主循环/关闭路径触发 L3 锁等待超时，以及 `wake` 自身 `watch_pass:986 save_state → state_store:752 write_json_state → state_store:322 state_lock → locking.py:137 raise LockTimeout`）。
   - 第二段（清理路径中断的直接证据）：`coord_supervisor.py:872 self._shutdown() → coord_supervisor.py:785 self._save_state() → coord_supervisor.py:510 state_store.write_json_state(domain="state") → state_lock → locking.py:137 LockTimeout: workspace lock busy: ...\coordination\state\.lock`。
   - 结论：`_shutdown()` 第 785 行的**首次状态写入就抛 `LockTimeout`**，导致其后的 `for name in COMPONENTS: self._stop_child(...)` 循环一行未执行，随后进程退出并伴随控制台 `^C` 字符。
2. **同日 L3 锁竞争加剧（wake 游标写超时）**：`wake.log` 中 `LockTimeout: workspace lock busy` 累计由 1 次增至 **4 次**（第 3135、6603、9303、11608 行），对应 audit `component_exited(wake, exit_code=1)` 时间点：`03:12:25Z`、`05:29:03Z`、`07:05:23Z`、`08:26:46Z`（04:33Z 后三次 supervisor 本体均扛住并重启了 wake，只有 03:12Z 那次 supervisor 本体随之死亡）。
3. **08:36:18Z 外部 `^C` 事件（DEFECT-AEP-7304 之外的新退出诱因）**：
   - `supervisor_sched_stdout.log` 在 03:12:51Z 之后内容零字节增长（前 17770 字节与 03:14Z 归档逐字节一致），08:36:18Z 仅末尾**追加 1 个字节 `^C`**（`len` 17770→17772，末尾变 `^C^C`）。
   - 同一分钟 `.local/lock_watch_evidence/observer_stdout.log` 也仅写入 2 字节 `b'^C'`，旧观测器 PID 92372（08:37:39Z 才由新实例 89844 接替）与旧 supervisor PID 98372 同时消失。
   - 两实例均出现 `^C` 指向**外部控制台 Ctrl+C 事件传播到任务计划程序派生的进程组**，而非 98372 因新一轮 LockTimeout traceback 自爆（08:36Z 无新 traceback 写入）。
   - 退出结果：audit **无** `supervisor_stopped` / 旧三组件 `component_stopping`，计划任务 2 分钟周期触发器于 08:37:29Z 拉起新 supervisor PID **57708**（三组件全新，wake/evolution/cockpit 后各自有一次进化循环 exit 2 的自恢复，见日志），观测器 08:37:39Z 重启为 PID 89844。**核查确认旧子进程 48168/70024/47592 均已退出，无孤儿残留**。
4. **存储层长卡顿旁证**：观测器 `fsync_spikes.jsonl` 记录 `2026-12-25T08:25:49Z` 一次 scratch fsync 探测耗时 **55,562.69ms（55.6s）**（`SPIKE_500MS`），说明本机存储栈存在数十秒级偶发阻塞。它能解释锁等待超 30s 的物理量级，但**尚未直接证明持锁者是谁、是否正卡在 fsync**。
5. **遥测窗口进展**：截至 `2026-12-25T08:41:35Z`，23 个序列中 22 个有效，最长连续有效步数达到 **501 步**（跨过 Google 约定的 500 步 `GO_ELIGIBLE` 标签门槛，但 `stage_label=GO_ELIGIBLE_LABEL_ONLY_NOT_PRODUCTION_GO`，`stage_d_eligible_now=false`，TimesFM 生产仍 `NO-GO`）。

### 根因状态标注
- `CONFIRMED_BY_STDERR_TRACEBACK`：清理动作被 `_shutdown` 入口处的 `_save_state()` 异常中断；同类结构风险也存在于 `_audit` 写异常（见 §3 故障注入实测）。
- `ROOT_CAUSE_UNCONFIRMED`：L3 `state/.lock` 的具体长期持锁者身份与持锁原因（是否卡在 fsync）仍未锁定；08:36:18Z `^C` 的发送源未定位（需排查本机脚本/终端工具对共享控制台或进程组发送 Ctrl+C 的行为）。

---

## 2. 源码级风险点清单（v0.7.29 `coord_supervisor.py`）

| 位置 | 现状代码行为 | 风险 |
| --- | --- | --- |
| `_shutdown():783-804` | 先改内存 `status=stopping` → `_save_state()`(L785) → 循环 `_stop_child`(L786-790) → `_save_state()`(L802) → `_audit("supervisor_stopped")` → `clear_stop` | L785 或 L802 任何一次 L3 锁超时都会中止后续清理循环；子进程未被清理即退出 |
| `_stop_child():731-781` | L739 `_audit("component_stopping")` 在 `proc.terminate()`（L748）**之前**且无 try 保护；L780 `_audit("component_stopped")` 也无保护 | audit 磁盘写/fsync OSError 会直接跳过 `terminate()` 并中断后续所有组件清理 |
| `_stop_child()` 后状态 | L791-796 对所有 enabled 组件无条件写 `row["status"]="stopped"` | 即使子进程顽固杀不死（`poll() is None`），也伪造 `stopped` 状态 |
| `_termination_target():668-675` | `isinstance(proc, subprocess.Popen)` 为 False 时直接 `identity=True`，不走 `verify_target_identity` | 非标准句柄/包装对象静默获得 `identity_verified=True`（测试已实测绕过身份失败注入）；真实 shim 包装时需注意身份语义 |
| `_force_kill():418-441` 与 `proc.terminate()` | `Popen` 指向 `.tools/agent-runtime/Scripts/python.exe` 外层进程（实测 `wake` 外层 70756 → 内层真进程 74800，`cockpit` 90964 → 45616） | `proc.terminate()` 杀掉外层后 `proc.wait()` 立即成功，**不进入 `TimeoutExpired` 强杀分支**，若内层子进程不随外层退出就会漏杀成孤儿（需 Job Object 句柄树保证） |
| `run():842-847` + `stop_requested():326` + `_shutdown():804` | 只要 `stop.json` 存在且 schema 匹配就消费并退出；异常崩溃来不及 `clear_stop` 时 marker 残留 | 陈旧 stop marker 使 2 分钟自愈拉起的新实例启动即自杀（故障注入测试 07 实测复现） |
| `_prepare_state():516-543` | 直接 `_empty_state` 覆盖内存，`_start` 写 `starting` | 前任未正常 shutdown（无 `supervisor_stopped`）被静默抹掉，下一轮无人知道有未清理遗留 |
| `write_json_state():752-762`（`state_store.py`） | 在 `with state_lock(...)` **锁内**执行 `_write_with_retry(... write_json_atomic)`（含 fsync）与 `_emit_audit(audit_sink...)` | L3 临界区内包含磁盘原子写与 fsync；若 `audit_sink` 有 I/O 也会拉长持锁时间（仅作观测设计，不改锁粒度/不移 fsync） |

---

## 3. 8 项故障注入验收测试与基线实测结果

新增文件：`tests/test_coord_supervisor_shutdown_resilience.py`（独立分支内，**未修改任何产品源码，未修改或放宽任何既有测试**）。

运行命令（在独立 worktree 根目录）：
```
PYTHONPATH=src K:/PythonProjects5/AEP-v0729/.tools/agent-runtime/Scripts/python.exe -m pytest \
  tests/test_coord_supervisor_shutdown_resilience.py tests/test_coord_supervisor.py -q
```

基线（`2da61bf`）实测结果：**新 8 项中 6 FAILED、2 PASSED；既有 `test_coord_supervisor.py` 18 项全部 PASSED（合计 6 failed, 20 passed，7.16s）**。

| # | ChatGPT 验收契约 | 测试用例 | 基线实测 | 基线失败表现（缺陷证据） |
| --- | --- | --- | --- | --- |
| 1 | Shutdown 时 L3 锁被占用仍能清理 | `test_01_shutdown_cleans_children_when_l3_lock_busy` | **FAIL** | `_shutdown` L785 抛 `LockTimeout` 逃逸，`run()` 未完成正常退出，子进程未被全部清理 |
| 2 | 状态写失败不阻断清理 | `test_02_state_write_failure_never_blocks_process_cleanup` | **FAIL** | `write_json_state` 持续抛 `LockTimeout` 时，直接调用 `sup._shutdown()` 在 L785 抛出，3 个子进程未清理 |
| 3 | 审计写失败不扩大权限也不阻断清理 | `test_03_audit_write_failure_neither_skips_stop_nor_expands_kill` | **FAIL** | `_stop_child` L739 `component_stopping` 审计抛 `OSError` 在 `terminate()` 之前逃逸，清理循环中断 |
| 4 | 身份验证失败不按名/PID 强杀 | `test_04_identity_mismatch_no_pid_tree_kill_and_keeps_denial_reason` | **PASS** | 现有白名单有效：拒绝 `_force_kill`（`taskkill` 树杀），记录 `reason_code=PROCESS_IDENTITY_MISMATCH` |
| 5 | 清理期间被强杀，下次可识别残留 | `test_05_killed_mid_shutdown_next_start_records_unclean_predecessor` | **FAIL** | 新实例静默覆盖前任 `status=stopping` 状态，无任何前任未干净退出/残留记录证据 |
| 6 | 部分退出逐一核验不伪造全部停止 | `test_06_partial_exit_verified_individually_no_fake_all_stopped` | **FAIL** | 对 `poll()` 仍存活的顽固组件也写入 `component_stopped` 并把组件状态标为 `stopped` |
| 7 | 旧 stop marker 存在不自我关闭 | `test_07_stale_stop_marker_does_not_self_shutdown` | **FAIL** | 1 小时前的旧 `stop.json` 被新实例第 1 个循环消费，`_stop_reason == "stop-file"` 自杀 |
| 8 | 新旧 supervisor 交叠不重复接管/强杀 | `test_08_overlapping_supervisor_no_double_takeover_and_scoped_cleanup` | **PASS** | `SingleInstanceLock` 返回 `EXIT_ALREADY_RUNNING(3)` 不 spawn；清理只作用于 `_procs` 自有句柄 |

测试编写过程中的一个额外教训（写入 §5 设计约束）：最初 `FakeProc` 不继承 `subprocess.Popen`，导致测试 4 进入 `_termination_target` 的 `else: identity=True` 分支，错误地让测试看起来绕过了身份验证。修正 `FakeProc(subprocess.Popen)`（不调父类构造器）后，测试才真实走到 `verify_target_identity` 分支。这印证了 §2 中 `isinstance` 分支绕过身份核验是测试与真实语义的混淆点。

---

## 4. 最小修复设计（P0 / P1 / P2 工作包，本分支评审通过前不改实现）

### WP0 / P0：Shutdown 进程清理与状态写入彻底解耦
1. **清理顺序倒置 + 每一步异常隔离**：
   `_shutdown()` 新顺序：
   - 设置内存 `status="stopping"`、记录停止开始墙钟（不再把“先写 state.json 成功”当作任何后续动作的前置条件）。
   - **先执行子进程清理循环**：对每个组件 `name` 独立包 `try...except Exception`（仅捕获 `Exception`，`KeyboardInterrupt`/`SystemExit` 的处理按 §4.6 信号协议）逐个执行 `_stop_child`；清理循环结束后再关闭日志句柄 `_close_handle`。
   - 清理全部完成后，再**尽力写一次**最终 state（`try: self._save_state() except Exception as exc: self._record_state_write_failure(...)`）与审计（`supervisor_stopped` 或 `supervisor_shutdown_incomplete`）；最后 `clear_stop` 与单实例锁释放放在 `run()` 的 `finally` 最内层确保执行（`lock.release()` 已在外层 `finally`，保持不动）。
2. **“尽力写 state”使用独立短超时，不改全局 30s**：
   - `_save_state` 增加关键字参数 `timeout: float | None = None`（仅 `_save_state` 内部透传给 `state_store.write_json_state(..., timeout=...)`，不传时行为与现在完全一致，主循环默认仍走原默认 30s）。
   - 仅在 `_shutdown` 的“非阻断尽力写”调用点传入有界短超时（建议 `shutdown_state_write_timeout=2.0s`，作为 `Supervisor.__init__` 可选参数默认值，不改锁本身常量）；超时失败只记独立诊断与 stderr，不影响已完成的清理结果。
3. **安全审计包装器 `_safe_audit`**：
   - 所有 shutdown/停止路径的 `self._audit` 包在 `_safe_audit(event, **fields)` 内：失败（`OSError` 等）写入 `sys.stderr` 单行摘要和独立诊断追加文件（见 WP1 的无锁追加器），**绝不抛出中断进程清理**。
4. **逐一核验退出、绝不伪造全部停止**：
   - `_stop_child` 结束后以 `proc.poll() is not None`（对真实 `Popen`）作为唯一“已退出”判据（FakeProc 同样按 `poll()` 判据）。
   - 已确认退出：写 `component_stopped`（含 `exit_code`、`termination`、`verified_exited=True`），组件状态 `stopped`。
   - 未确认退出：写 `component_stop_unverified`（含 `deny_reason`、`poll_result`），组件状态 `exit_unverified`（新状态值需同步评估 cockpit/消费方兼容性——若状态值受守线约束则保留字符串白名单：使用既有 `status` 允许值集合并另设布尔 `exit_verified: false`，见 §6 待裁决项 Q5）。
   - 只要任一组件 `exit_verified` 为 False，就不写 `status="stopped"` 成功态；写 `supervisor.status="stopped"` 但附带 `cleanup_incomplete: true` 或直接 `supervisor_stopped` 携带 `cleanup_incomplete: true` 且 `run()` 返回非 0（建议返回退出码 `4 = EXIT_SHUTDOWN_INCOMPLETE`）。绝不静默伪造成功。
5. **进程句柄树与 shim 双层（Job Object 方案，Windows）**：
   - `_start_component` 在 Windows 下为本实例新建组件创建专用 Job Object，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，并用 `AssignProcessToJobObject` 绑定**自己刚 `Popen` 返回的子进程句柄**（`proc._handle` / `HANDLE(proc.pid)` 打开仅限 PROCESS_SET_QUOTA|PROCESS_TERMINATE，优先直接用 Popen 持有句柄句柄值）。
   - 清理时：`proc.terminate()` 后若超过 `grace_seconds` 未退出，或需要确保整棵 shim 树退出时，**关闭本实例持有的 Job 句柄**（句柄操作，不做 PID 查找，不读 state.json，天然限定本实例创建的进程树）。
   - 若 Job 创建/分配失败（例如外层进程已退出导致分配失败），退回现有 `_force_kill` 路径，且严格保留 `authorize_termination(force=True)` 白名单闸门（`identity_verified=True` + `grace_elapsed=True` + `handle_source` 白名单 + `execution_id` 匹配）。
   - 该方案只作用于 `_start_component` 为本实例创建的进程句柄及其所属 Job，**绝不扫描全表按名字杀进程、绝不根据旧 state.json 里的 PID 去杀前任残留进程**。
6. **陈旧 stop marker 与前任未干净退出**：
   - **陈旧 stop marker**（修复测试 07）：
     - `request_stop` 保留现有 schema 兼容字段（不改 STOP_SCHEMA 名称以防旧客户端拒绝），新增可选字段 `created_at_epoch` 与可选 `target_execution_id`。
     - 新实例启动时：记录 `self._started_epoch_wall = time.time()`（与 `self._clock()` 对齐）。主循环检测到 marker 时，若 `target_execution_id` 存在且不等于 `self._execution_id` → 视为非本实例请求，忽略并记审计；若无 `target_execution_id`，解析 marker `at` 时间戳，**早于本实例启动时间** → 视为陈旧 marker：将其**原子重命名**（`os.replace`，不删除、不丢字节）到 `coordination/supervisor/stale_stop_archive/stop.<utc>.json` 并写审计 `stale_stop_marker_archived`，继续正常运行（不自杀）。若 marker 时间不可解析，保守忽略本次并记 `UNKNOWN` 不直接自杀（需裁决 Q4）。
     - 崩溃退出前即使没跑到 `clear_stop`（`_shutdown` 中途被杀），因为 marker 已被改名归档或下次启动时被时间判陈旧，也不会形成“每 2 分钟拉起自杀一次”的死循环。
   - **前任未干净退出识别**（修复测试 05）：
     - `_prepare_state()` 覆盖前先调用只读 `read_state(self.root)` 读取旧快照：若旧 `supervisor.pid` 非空且 `status in ("running","starting","stopping","backoff")`（或旧 `updated_at` 无对应 `supervisor_stopped` 审计事件）→ 在初始化后立即写审计 `prior_unclean_shutdown_detected`（含旧 pid、旧 execution_id、旧 status、旧 `updated_at`、前任声称 `running` 的组件 pid 清单），并在新 state `supervisor.prior_instance` 中记录该摘要。
     - 这仅是**识别与入账**，不授予对前任残留 PID 的任何强杀权限；如需后续接管清理，另行走授权白名单流程。

### WP1 / P1：锁竞争诊断（不改 30s 超时、不改锁粒度）
1. **诊断写盘绝不重入 L3 锁**：
   - 独立追加器 `_append_lock_diagnostic(payload)`：只写 `coordination/supervisor/lock_contention_diagnostics.jsonl`（独立新文件，**不碰 `audit.jsonl`、不碰 `state/.lock`、不写 `state.json`**），使用普通 `open("a", encoding="utf-8")` 追加 + `flush()`（不额外 fsync 以防在 I/O 卡顿现场再次卡死；记录字段 `fsync_skipped: true`）。
2. **记录点与字段**：
   - 在 `_save_state` 捕获到 `LockTimeout` 时（抛出前或捕获后）记录一条诊断：`domain="state"`、`lock_path`、`acquire_started_at_utc` / `timeout_seconds` / `elapsed_wait_seconds`（由 monotonic 计算或至少记录等待预算）、`pid`、`thread_id`、`thread_name`、`caller`（调用栈最内 3 帧 `file:line:func`）、`exit_path`（枚举：`main_loop_save` / `shutdown_pre_stop_best_effort` / `shutdown_post_stop_best_effort` / `startup_save` / `wake_watch_save_state`）。
   - **进程内持有者快照**：只读读取 `federation.locking._HELD`（在 `_REGISTRY` 上用非阻塞 `acquire(blocking=False)` 拿锁保护字典遍历，拿不到就直接标记 `registry_busy=True` 立即返回，绝不阻塞在 `_REGISTRY` 上造成二次等待）→ 输出 `in_process_holder_thread_id`、`in_process_holder_depth`、`in_process_acquiring`，回答“是不是本进程内另一个线程持锁超过 30s”。
   - **跨进程持锁者候选（只读辅助，不在故障现场强依赖）**：可选通过 Windows Restart Manager（`RmStartSession`/`RmRegisterResources`/`RmGetList`）查询当前打开 `.lock` 文件句柄的进程 PID 列表（设总预算 ≤300ms，超时或失败写 `cross_process_holders: "UNKNOWN"`，绝不因查持锁者而阻塞清理）。
   - 同样应用于 `wake_daemon.save_state` 的 LockTimeout（Google 最小修复第②点）：在独立分支后续阶段对 `wake_daemon.py` 另列变更说明；wake 遇 LockTimeout **跳过本轮游标保存**而不是 `exit 1`（保持 `inbox_gate` 等语义不变，下一轮重读游标或从 state 恢复——需确保跳过游标保存不会导致信箱重复 ACK 或重复派发：由于游标未写成功而内存已推进，若跳过写盘后继续使用内存游标继续派发，会导致**实际已派发但未持久化游标**，重启后重放派发；正确做法应是**跳过本轮后续派发动作或将本轮标为未完成并重试**，不能简单“吞掉 LockTimeout 当成功”。详见 §6 待裁决 Q3——这是与 Google 建议交互的重要实现细节）。

### WP2 / P2：L3 临界区观测（先测量，不改粒度/不移 fsync）
- 设计在 `state_store.state_lock` 内可选挂接只读计时（默认关闭，通过环境变量 `AEP_L3_HOLD_TIMING=1` 开启）：记录每次持锁 `acquire_wait_ms`、`hold_ms`（临界区总耗时）、`caller_domain`、`path` 到独立的环形缓冲/周期性聚合统计文件（绝不每写一次就在锁内再写一次别的锁）。
- 目的：用数据验证“持锁者在锁内卡在 fsync/audit I/O”的假设，以及锁等待超时（30s）与外部 fsync 55.5s 尖峰的相关性，而不预先改锁粒度。

---

## 5. 与两位 AI 第 3 轮裁决的对照

| 裁决来源 | 要求 | 本设计映射 |
| --- | --- | --- |
| Google R3（冻结 v0.7.29 + v0.7.30 P0 最小三点） | `_shutdown` 先清理再尽力写状态；wake 遇 LockTimeout 处理并降低空闲刷盘；7302 时间戳解析 | WP0 覆盖第①点；wake 游标“安全跳过”语义见 WP1.2 与 Q3（防重放）；主循环 `_save_state` 频率调整（如空闲期合并写）可在后续单独提案，不改锁粒度；7302 属采样器独立修复不在本分支混入 |
| ChatGPT R3（独立分支、不改 v0.7.29/不合并） | WP0 shutdown 解耦、WP1 锁诊断、WP2 L3 观测 + 8 项测试 | 本文件与 `test_coord_supervisor_shutdown_resilience.py` 完整对齐 |

---

## 6. 提交两位 AI 评审的裁决问题（第 4 轮同步）

- **Q1**：当 `verify_target_identity` 明确返回 `False`（身份不匹配，存在 PID 复用嫌疑）时，现有代码在 `authorize_termination(force=True)` 拒绝后仍会 fallback 到句柄 `proc.kill()`。本设计建议：`identity is False` 时**连 `proc.kill()` 也不执行**，仅记录 `identity_mismatch_no_kill`（句柄虽未按 PID 查找，但指向对象身份已证伪）。是否认可收紧？
- **Q2**：Windows shim 双层（外层 `Scripts\python.exe` + 内层真子进程）清理采用“本实例创建句柄绑定的 Job Object（`KILL_ON_JOB_CLOSE`）+ 白名单失败兜底原路径”是否认可？
- **Q3**：Google 建议“wake 游标保存遇 LockTimeout 捕获跳过本轮”。为避免“内存游标推进但磁盘未保存导致后续信箱重放/重复派发”，独立分支建议改为“捕获 LockTimeout 后**将本轮游标标记为未持久化并放弃基于新游标的后续动作/保持旧游标重试下一轮**，绝不 `exit 1`”。请确认语义口径（跳过的究竟是‘写盘失败’还是‘本轮处理事务’）。
- **Q4**：陈旧 stop marker（无 `target_execution_id` 且 `at < 本实例启动时间`）采用**重命名归档到 `stale_stop_archive/`（不删除）+ 写审计 + 继续运行**是否认可？marker 时间不可解析时按保守忽略处理是否合适？
- **Q5**：`component` 状态字段若存在外部守线枚举（例如只认 `running/stopped/backoff/pending/disabled`），“未确认退出”是否采用 `status` 保持既有枚举之一 + 显式布尔 `exit_verified: false`（并由 `cleanup_incomplete` 汇总），以免触发状态机拒绝？（本分支实现前先跑守线检索 `COMPONENT_STATUS` 或状态枚举断言。）
- **Q6**：WP1.2 中 wake 组件的 LockTimeout 捕获与诊断，以及 Google 提到的“supervisor 空闲期降低 `state.json` 刷盘频率”是否纳入本独立分支的下一批 commit，还是继续保持本分支只做 supervisor shutdown 单一职责？

---

## 7. WP0/WP1 实现记录与实测结果（第 4 轮双 AI APPROVE 后执行）

> 授权边界（两位 AI 第 4 轮一致口径）：仅批准在独立分支实现 WP0/WP1；**不合并、不 push、不打 tag、不改版本号、不发 Release，不改 v0.7.29 运行实例与主仓 WIP**。WP2 仅保留设计提案，本轮**未实现** WP2 代码；wake 游标事务语义（Q3）与空闲期降刷盘另列后续独立提案，本轮**未修改** `wake_daemon.py` 与 30s 锁超时 / fsync / 锁粒度。

### 7.1 分支与改动范围

- 分支：`feature/defect-7303-7304-supervisor-shutdown`（worktree `K:/PythonProjects5/AEP-fix-7303-7304`）。
- 代码改动文件（仅 2 个）：
  - `src/agent_evolution_protocol/coordination/coord_supervisor.py`
  - `tests/test_coord_supervisor_shutdown_resilience.py`
- 未触碰：`state_store.py`、`locking.py`、`wake_daemon.py`、`timeout_recovery.py`、`safety_gate`、版本号与任何发布配置。

### 7.2 两位 AI 第 4 轮附加条款的落实

| 条款 | 落实方式 |
| --- | --- |
| Q2(a) `identity=False` 禁止一切终止（含句柄 terminate/kill） | `_stop_child` 在 `identity is False` 时不调用 `terminate`/`kill`/`_force_kill`，并调用 `_ChildJob.release_without_kill()` 先清 `LimitFlags=0` 再关 Job 句柄，避免 `KILL_ON_JOB_CLOSE` 连带终止被拒目标；写 `component_stop_denied`（`reason_code=PROCESS_IDENTITY_MISMATCH`）并返回 `exit_verified=False`（整体退出码 `EXIT_SHUTDOWN_INCOMPLETE=4`）。 |
| Q2(b) 本实例 Job Object 绑定 shim 双层树 | `_start_component` 对 Windows 真 `subprocess.Popen` 立即创建匿名 `_ChildJob`（不设 `BREAKAWAY_OK`，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）并 `AssignProcessToJobObject`；记录 `job_backed` 与 `job_assign_failed` 降级审计。Job 绑定保证外层 `Scripts\python.exe` shim 与其内层子进程同属一棵树被关闭清理。 |
| Q2(c) 陈旧 stop marker 归档而非删除 | 无 `target_execution_id` 且 `at` 早于本实例启动（容差 5ms）时，二次比对原文未变后 `os.replace` 原子重命名至 `supervisor/stale_stop_archive/`，审计记录原始字节、sha256 与 `unchanged`；带 `target_execution_id` 且不匹配本实例的 marker 忽略不消费；时间不可解析保守忽略（`stop_marker_ignored`）。`request_stop` 默认输出严格保持既有 4 键契约（仅显式传 `target_execution_id` 时附加该键），时间戳以 `at` 为准。 |
| Q2(d) 退出核验字段真实 | 只有 `proc.poll()` 非 None 才写 `exit_verified=True` 与 `component_stopped`（已退出为 `ALREADY_EXITED` / 观测到退出码 `EXIT_CODE_OBSERVED`）；未确认退出不改 `status` 既有枚举，写 `exit_verified=False`、`verification_reason` 与 `component_stop_unverified`；整体汇总 `cleanup_incomplete` 与 `EXIT_SHUTDOWN_INCOMPLETE(4)`。 |
| ChatGPT ① 清理与状态/审计解耦 + 逐组件隔离 | `_shutdown` 先对每个组件 `try/except/finally` 隔离执行 `_stop_child`、关闭句柄与 Job，最后才 `_save_state_best_effort`（默认 2s 有界超时）与 `_safe_audit`；任何写状态/审计异常绝不阻断清理。主循环 `save` 遇 `LockTimeout` 记诊断继续运行，不自杀。 |
| ChatGPT ⑤ 诊断系统不制造新阻塞链 | 独立 `supervisor/lock_contention_diagnostics.jsonl`：普通 append+flush（不 fsync）、不进 L3 锁、`_REGISTRY` 仅 `acquire(blocking=False)` 非阻塞探测持有者 TID；所有异常吞掉。`_safe_audit` 吞审计写异常。 |
| `prior_unclean_shutdown_detected` 仅为证据 | `_prepare_state` 只记录前任未清洁状态证据写入审计，绝不据此终止任何旧 PID。 |

### 7.3 实测发现并修复的 3 个实现期缺陷（测试驱动拦截）

1. **诊断字段名笔误**：`threading.get_name()` 不存在（正确为 `threading.current_thread().name`），被吞异常兜底静默吞掉导致诊断文件未生成 → 测试 1 拦截，已修正。
2. **关闭时覆盖崩溃退出码**：初版 `_stop_child` 在有意停机时写 `last_exit_code`，覆盖了此前子进程崩溃的 `last_exit_code=1` → 既有测试 `test_crashed_child_is_restarted_after_backoff` 拦截，已移除该覆盖（`last_exit_code` 保持仅记录非计划退出语义）。
3. **`request_stop` schema 扩展破坏精确字典断言**：既有测试断言返回精确 4 键字典 → 改为默认不附加新键、不引入有歧义的 `created_at_epoch`（统一从 `at` 解析），同步消除了 `datetime` 入参被错算成当前 epoch 的隐患。

### 7.4 测试矩阵

- **基线（未改源码 `2da61bf`）**：新增 8 项故障注入测试 `6 failed, 2 passed`（1、2、3、5、6、7 失败；4、8 通过）；既有 `test_coord_supervisor.py` 18 项全通过。
- **实现后**：扩充至 **11 项**故障注入测试（新增 9：非 Popen 身份不匹配不被对象类型绕过；10：诊断文件打开抛 OSError 不影响清理与返回 True；11：**Windows 实机 Job Object 真进程测试**——真 Popen spawn 外层 Python 再 spawn 孙进程写 PID 文件，验证 Job 成员列表同时含外层与孙进程 PID，`_shutdown()` 后外层退出且孙进程从 toolhelp 快照消失）。
- **首轮 4 文件门禁**（11 新测试 + `test_coord_supervisor.py` + `test_coord_supervisor_log_rotation.py` + `test_timeout_recovery.py`）：`123 passed, 28 subtests passed in 26.57s`。
- **扩展 11 文件回归门禁**（上述 4 文件 + `test_state_store.py` / `test_state_store_convergence.py` / `test_state_store_migration.py` / `test_convergence_wiring.py` / `test_evidence_gate.py` / `test_quota_failover.py` / `test_subagent_evidence.py`）：**`294 passed, 110 subtests passed in 175.34s`**，退出码 0。完整输出归档于 `AEP-Live-Arena/.local/longrun_issues/WP0_WP1_TEST_GATE_20261225.log`。

### 7.5 尚未关闭的后续事项（均不在本轮合并/上线范围）

- WP2 锁观测插桩：仅设计提案，未实现。
- wake 游标持久化失败事务语义（未落盘游标不得推进内存派发游标，记 `PERSISTENCE_COMMIT_FAILED` / outbox 幂等）：另列 P1 设计与故障窗口测试，本轮未改 `wake_daemon.py`。
- 空闲期降低刷盘频率与观测器 8s 阈值耦合评估：另开提案。
- 控制台隔离（`CREATE_NEW_PROCESS_GROUP` / `DETACHED_PROCESS` 与 stdout/stderr 独立句柄）实机实验：独立于 WP0/WP1，未改线上计划任务 XML。

### 7.6 第 5 轮评审修订（Google `APPROVE_WITH_CONDITIONS` / ChatGPT `REQUEST_CHANGES`）

- **Job 句柄生命周期收口**：`_start_component` 仅在 `assign` 成功后才把 Job 存入 `_jobs`，分配失败的空 Job 立即关闭；覆盖旧 Job 前先关旧句柄。`_poll_component` 子进程自然退出时同步 pop 并 `close_job`。`_shutdown` 在每组件 `finally` 中兜底 pop 并关闭任何残留 `self._jobs` 项（删除原空 `pass` 块）。
- **`release_without_kill` 强化**：新增 `_clear_kill_on_close()`（`SetInformationJobObject` 后用 `QueryInformationJobObject` 信息类 2 回读确认 `LimitFlags & 0x2000 == 0`），重试 3 次；只有确认清除才 `close_job` 并返回 True。若清除失败/异常：保持句柄打开、置 `_keep_open_on_gc=True`、`__del__` 拒绝关闭、由 Supervisor `self._unclosed_safe_jobs` 强引用持有防 GC 关句柄，审计 `job_safe_released=false` 如实上报残余风险（Windows 内核语义下，进程退出时未清除标志的 Job 句柄被 OS 关闭仍可能触发终止，已向 AI 如实披露）。
- **非继承句柄**：`CreateJobObjectW` 后显式 `SetHandleInformation(h, HANDLE_FLAG_INHERIT, 0)`，失败则不使用该 Job 句柄（关闭并报 `job_assign_failed`），避免子进程继承 Job 句柄。实测 x64 结构体布局：`ExtLimit` sizeof=144、`BasicLimit` sizeof=64、`LimitFlags` offset=16。
- **身份三态严格化与既有契约冲突发现（重要裁决点）**：
  - `_termination_target` 将 `identity` 严格归一化为 `True` / `False` / `None`（非 bool 真值如 `"yes"`、`1` 一律归 `None`，绝不当作 `True`）。
  - `identity is False`（身份明确不匹配）：零终止（句柄 terminate/kill、taskkill、Job close 全禁），Job `release_without_kill`。
  - **冲突实测**：若按 ChatGPT R5 提议将 `identity is None`（未验证/元数据缺失）也一律禁止句柄 terminate/kill，会直接导致未修改的既有 `test_timeout_recovery.py` 中 **2 项测试失败**（`test_supervisor_unverifiable_identity_still_terminates_via_handle`、`test_supervisor_unverifiable_identity_falls_back_to_handle_kill`）。这两项既有契约明确规定：对 `identity=None`（`_process_started_token` 缺失），允许对本实例持有的 `Popen` 句柄做 handle-bound `terminate()` / `kill()` fallback（`fallback="handle_terminate"` / `"handle_kill"`），但**禁止 PID 树杀 `_force_kill`**（`force_calls == []`）。
  - 本分支遵循“不修改/不弱化既有测试”红线，保留 TASK-004 双层契约：`identity=None` 时 Job 句柄走 `release_without_kill`（绝不 `close_job` 连带杀内层树）、`_force_kill` 仅限 `identity is True` 且 `authorize_termination` 白名单放行，句柄级 terminate/kill 维持既有契约。是否在后续单独提案将 `identity=None` 也改为零终止（需同步修订 `test_timeout_recovery.py` 契约），已提交两位 AI 第 6 轮显式裁决。
- **WP1 诊断字段语义澄清**：保留 `in_process_holder`（仅本进程 `_REGISTRY` 观测），新增 `external_holder="UNKNOWN"`、`holder_identity_verified=False`、`diagnostic_completeness`（`"IN_PROCESS_ONLY"` / `"IN_PROCESS_UNAVAILABLE"`），不再让外部读者误把进程内无持锁当成跨进程无持锁。
- **新增测试与门禁实测**：新增 test_12（4 参数：None/非布尔/缺键/非布尔键，验证绝不树杀、Job 绝不 close_job、非布尔归一为 None）、test_13（Job 标志清除失败时 `CloseHandle` 零调用、`__del__` 不关闭、目标未终止、`job_safe_released=false`）、test_13b（真 Win32 Job 非继承与清除回读）、test_14（自然退出与残留 Job 句柄关闭无泄漏）、test_15（真实跨线程 OS 文件锁持有触发真 `LockTimeout` → `_shutdown` 清理全部子进程 + WP1 诊断文件捕获真错误与 `external_holder="UNKNOWN"`）。**扩展 11 文件门禁：`302 passed, 110 subtests passed in 135.12s`，exit=0。**

### 7.7 第 6 轮评审修订（Google `APPROVE` / ChatGPT `REQUEST_CHANGES`；双方 `identity=None` 一致选 A）

- **第 6 轮双 AI 裁决**：Google 对 `b040b2d` 给出 `APPROVE` 并同意选项 A（但其定制包未含 `_shutdown` 全文且尾部在 `（仅指` 处被 URL 截断）；ChatGPT 对 `b040b2d` 给出 `REQUEST_CHANGES` 并明确选 **选项 A**（保留 TASK-004 双层契约，不改 `test_timeout_recovery.py` 两项既有测试）。两方 APPROVE 状态不一致时以 ChatGPT 新发现的 P0 项继续修订，不以旧 commit 单方批准冒充分支闭合。
- **P0-A（`_shutdown` 残留 Job 无条件 `close_job`）**：删除 `finally` 中无条件 `leftover_job.close_job()`。残留 Job 一律走 `_safe_release_and_verify_tree`（先查成员再 `release_without_kill`）；释放失败保持句柄打开、存入 `self._unclosed_safe_jobs` 强引用并记 `job_safe_released=False`。收紧自写 test_14 残留断言；新增 test_16（模拟 `_SimK32`）与 test_16b（真 Win32 子进程实测：`proc=None` + 含活动子进程的残留 Job → 子进程存活、句柄安全释放、`_shutdown()` 如实返回 False）。
- **P0-B（异常退出与 GC 绕过安全释放）**：
  - `_ChildJob.__del__` 改为**完全显式生命周期**（不再在 GC/`__del__` 中调用任何 `close_job`），从根上消除栈帧回收/解释器退出时误关 `KILL_ON_JOB_CLOSE` 句柄杀树的可能。
  - `_stop_child` 拆为异常安全外壳 + `_stop_child_inner`：任何异常（含 `_termination_target`、`authorize_termination`、`proc.poll` 抛错）先经 `_safe_release_job` 安全释放 Job、记诊断并更新 `row` 后重抛，由 `_shutdown` 逐组件隔离并记 `CLEANUP_EXCEPTION`。test_17 对 5 个注入点逐一验证零未授权 `CloseHandle`、GC 后句柄仍不被关。
- **P0-C（根进程退出 ≠ 进程树清理完成）**：
  - 拆分 `root_process_exit_verified` 与 `job_tree_cleanup_verified`；整体 `exit_verified` 与 `cleanup_complete` 必须两者同时为 True。Job 安全释放前查成员：仅当释放成功且释放前成员列表确为 `[]` 才判树已清理；成员非空或查询未知（None）则 `job_tree_cleanup_verified=False`、整体不标 `stopped`（状态置 `stop_incomplete`，发 `component_stop_unverified` 而非 `component_stopped`）。
  - `active_process_ids()` 查询失败/句柄已关/重查 4 次仍不完整均返回 `None`（区分空列表 `[]`）；检测到 `NumberOfAssignedProcesses` 超缓冲区时自动扩容重查，绝不把截断前缀当全量（test_18、test_19、test_20 覆盖查询失败、成员超初始缓冲与成员存活）。
- **P0-D（`close_job()` 返回值）**：所有授权关闭路径统一检查 `bool(job.close_job())`，返回 False 时保留强引用并令 `tree_ok=False`（test_21 覆盖运行中与已退出两种分支）。`_poll_component` 自然退出关闭返回值亦纳入检查。`_close_handle` 捕获范围扩至 Exception 并写独立诊断。
- **选 A 附加边界（句柄来源证明）**：`created_by_current_execution` 改为由 `any(proc is p for p in self._procs.values())` 实算得出（不再固定写死 True）；`_shutdown` 在调用 `_stop_child` 期间保留 `proc` 于 `self._procs`（`finally` 中再 pop），`identity=None` 下仅当 `proc` 确在本实例持有映射中才允许句柄 terminate/kill，否则拒绝终止并记 `HANDLE_NOT_HELD_BY_SUPERVISOR`。
- **Stop marker 生命周期绑定与乐观复查（P1 按 P0 从严）**：`_shutdown` 仅在 `cleanup_complete` 时调 `_clear_consumed_stop_marker`：非空 `target_execution_id` 必须与 `self._execution_id` 精确相等；无 `target_execution_id` 的旧格式 marker 要求 `created_at_epoch` 或 `at` 可解析且不早于本实例启动（不可解析时间戳不再清除）。删除前做原始字节二次比对。代码注释与 docstring 明确写明：这是乐观复查而非原子 CAS，最后读与 unlink/replace 之间仍存在残余 TOCTOU 窗口。`_archive_stale_stop_marker` 的 `mkdir` 纳入 `try/except OSError`，自动建目录，`PermissionError`/并发改写安全返回 False（test_22、test_23 覆盖）。
- **门禁实测**：11 文件扩展回归（既有测试零修改）`317 passed, 110 subtests passed in 109.02s`（较 R6 基线 302P 净增 15 项，含 subtests 110 持平），日志 `WP0_WP1_TEST_GATE_R7_20261225.log`。仍未 push、未 merge、未打 tag、未替换线上 v0.7.29 实例。

### 7.8 第 7 轮评审修订（Google `APPROVE` / ChatGPT `REQUEST_CHANGES`；R8 结构性消除 Job 关柄杀树残余）

- **第 7 轮双 AI 裁决**：Google 对 `c381b43` 给出 `APPROVE`（逐项确认 P0-A/B/C/D、marker、成员查询、选项 A 两边界均闭合）；ChatGPT 对 `c381b43` 给出 `REQUEST_CHANGES`（认可 P0-D 已闭合与整体收敛方向，但指出 P0-A 残余边界——`KILL_ON_JOB_CLOSE` 清除失败时仅靠 Python 强引用不能阻止 Supervisor 进程退出/被计划任务终止/崩溃时 OS 回收句柄触发内核杀树；P0-C 的 `identity=True` 路径把 `CloseHandle` 成功当树清理成功；P0-B 需补 `_close_handle` 源码与异常注入；P1 建议将共享 `stop.json` 迁移为按 execution_id 隔离的不可变请求文件；test_16b 清理条件需修正；需真实 Win32 多成员查询与终止后复查）。按更严意见继续 R8 修订，不拿旧 commit 的单方 APPROVE 宣称闭合。
- **R8 核心架构收敛（结构性消除关柄杀树风险）**：
  - `_ChildJob` **永不启用** `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000)`：创建时显式 `SetInformationJobObject` 设 `LimitFlags=0` 并立即 `QueryInformationJobObject` 信息类 2 回读确认为 0，否则关闭句柄拒绝使用（fail-closed）；`kill_on_close_armed=False` 由构造保证。
  - 因此 `CloseHandle` 在任何时刻（显式关闭、GC/`__del__`、异常栈展开、Supervisor 正常退出/被 `schtasks /end`/崩溃/系统强制回收句柄）**在内核语义上都不可能终止 Job 成员**，不再依赖“清除标志失败时保留 Python 强引用”的脆弱承诺；如实说明：Supervisor 意外死亡时子进程不再被 Job 连坐清理（与 v0.7.29 无 Job 基线一致，孤儿仍由租约/process_census 发现）。
  - 授权树终止改为**显式** `_ChildJob.terminate_tree()`（`TerminateJobObject`），仅由 `identity=True` 且 `authorize_termination(force=True)` 白名单放行路径调用；随后 `wait_members_exit()` 轮询 `active_process_ids()` 直至 `[]` 才判 `job_tree_cleanup_verified=True`；查询为 `None`/超时仍有成员 → `tree_ok=False`，不虚报清理完成。`release_without_kill()` 保留为纵深防御回读校验（标志必为 0 才关柄；回读失败保持句柄打开并记 `job_safe_released=False`）。
  - `identity=True` 路径（运行中与 `pre_code` 已退出两分支）不再把 `CloseHandle` 成功等同于树清理：`CloseHandle` 仅作句柄记账（返回值仍按 P0-D 检查），树清理由“终止调用 + 成员退出核验”决定；自然退出 `_poll_component` 绝不终止 Job 成员，只如实记录残留成员并置 `job_tree_cleanup_verified=False`。
- **P0-B 外层异常隔离**：`_shutdown` 的 `finally` 中 `_procs.pop` 与 `_close_handle` 各自 `try/except`，即使 `_close_handle` 被注入抛错也不会中断后续组件清理；`_safe_release_job`/`_keep_job_reference`/`_close_job_checked` 全链路吞异常且保持强引用；新增 test_27（注入 `_close_handle` 抛错仍清理全部 3 组件并写诊断）与 test_28（`release_without_kill` 抛错 + `_termination_target` 抛错路径保持强引用且零 `terminate_tree`/零 `close_job`）。
- **P1 marker 改为按 execution_id 隔离的不可变请求文件**：新增 `stop_requests_dir(root)=supervisor/stop_requests/`、`execution_stop_path(root, execution_id)`（合法字符直用，异常字符/路径穿越走 sha256 文件名）、`read_execution_stop`、`clear_execution_stop`。`request_stop(..., target_execution_id=...)` 使用 `O_CREAT|O_EXCL` **独占创建**，已存在则抛 `FileExistsError` 绝不覆盖；主循环优先读取本实例专属请求文件（`marker_source=execution_scoped`），`_clear_consumed_stop_marker` 只 unlink 自己 execution_id 的文件（独占所有权，无跨实例竞态）。旧 `stop.json` 仅作兼容入口：只有主循环本次确实消费了该精确字节（记录 sha256）且清理时字节未变才清除，否则保留；`_archive_stale_stop_marker` 保持乐观复查非 CAS 的诚实说明（test_22/23 覆盖：他人请求文件不被删、独占创建不覆盖、不同实例不清彼此文件、消费后字节变化跳过、路径穿越安全、旧格式未消费不清）。
- **真实 Win32 测试补齐**：
  - test_24：`identity=True` 真实 Job（root+孙进程），`_shutdown()` 后 `job_tree_cleanup_verified=True`、审计 `job_tree_cleanup` 含 `job_terminated=True`、`members_after=[]`，root 与孙进程均退出。
  - test_25：真实 Win32 多成员查询：通过 `_pid_query_min_bytes=24` 把初始缓冲缩到 2 个 PID 槽位，root+3 子进程（运行器 venv/控制台可能附加成员）触发真实内核“缓冲不足返回 FALSE+所需长度”扩容路径并返回全部成员；随后 `terminate_tree()` + `wait_members_exit()` 验证空并关闭，子进程全部退出。`active_process_ids()` 相应增强：`not ok` 时若 `needed > size` 则按所需长度扩容重试（不再直接返回 None）。
  - test_26：真实 Win32 结构性证明——独立 helper 进程创建 Job（确认 `kill_on_close_armed=False`、回读 LimitFlags=0）、派生并分配子进程后**不关闭 Job 句柄直接 `os._exit(0)`**，OS 回收句柄后子进程仍存活（由父测试工具链核验后清理），直接证明 Supervisor 退出/崩溃不会因 Job 关柄杀树。
  - test_26b：`identity=False` 与 `identity=None` 分别注入回读失败，断言 `TerminateJobObject` 0 次、`CloseHandle` 0 次、句柄强引用保留、`kill_on_close_armed=False`、`limit_flags=0`；False 零终止，None 仅句柄 terminate。
  - 修正 test_16b 清理条件（基于本地 `proc` 无条件清理，避免测试子进程残留）。
- **门禁实测**：11 文件扩展回归（既有测试零修改）`324 passed, 110 subtests passed in 138.22s`（R7 基线 317P → 净增 7 项，subtests 110 持平），日志 `WP0_WP1_TEST_GATE_R8_20261225.log`。仍未 push、未 merge、未打 tag、未替换线上 v0.7.29 实例。

### 7.9 第 8 轮评审修订（Google `APPROVE a860354` / ChatGPT `REQUEST_CHANGES` 仅剩 marker；R9 闭合 marker 并发与碰撞）

- **第 8 轮双 AI 裁决**：Google 对 `a860354` 给出 `APPROVE`（逐项确认 P0-A 无 kill-on-close 结构性闭合、P0-C 显式终止+成员核验、P0-B 异常隔离、P1 execution_id 隔离 marker、真实 Win32 多成员查询与终止后复查）；ChatGPT 对 `a860354` 给出 `REQUEST_CHANGES`，但明确 **R7-P0-A / P0-B / P0-C / P0-D 全部关闭**（认可无 KILL_ON_JOB_CLOSE 结构性消除误杀、显式 TerminateJobObject+wait_members_exit 空核验、异常隔离与真实 Win32 证据），**唯一阻塞项为 marker 两项**：(1) 旧共享 `stop.json` 仍存在非原子读后删除/归档竞态（要求保留读取兼容但不得继续无互斥的自动 unlink/archive，除非引入可证明的跨进程互斥或原子所有权协议）；(2) `execution_stop_path` 的 `:`→`_` 映射非严格单射（`worker:01` 与 `worker_01` 碰撞），且 `clear_execution_stop` 未复核文件内 `target_execution_id`；另有 P2：补 test_16b 清理源码确认、test_24 失败清理同时兜底 inner PID。
- **R9 marker 闭合实现**：
  - **无碰撞路径编码**：`execution_stop_path(root, execution_id)` 一律使用原始 `execution_id` 的完整 SHA-256 作为文件名 `execution_<sha256>.json`（严格单射，`worker:01` ≠ `worker_01`）；`clear_execution_stop` 先读文件校验 `schema` 与 `target_execution_id == execution_id` 精确匹配后才 unlink，不匹配/缺失/异常返回 False 且保留文件（新增 test_22 碰撞与篡改回归）。
  - **旧 `stop.json` 跨进程互斥协议**：新增 `stop_lock_path(root)=supervisor/stop.lock` 与 `stop_file_lock(root)` 上下文管理器——用 OS 字节范围锁（Windows `msvcrt.locking`，POSIX `fcntl.flock`）实现真正跨进程互斥，同线程可重入，超时 3s 抛 TimeoutError；所有 AEP 旧格式写/清/消费/归档路径（`request_stop` 无 target、`clear_stop`、主循环 `_consume_legacy_stop_marker`、`_archive_stale_stop_marker`）统一获取该锁。旧格式主循环消费改为在锁临界区内完成“读取→归属/新鲜度校验→字节复查（防非协作写入者的纵深防御）→unlink”；`_clear_consumed_stop_marker` 不再在 shutdown 触碰旧 `stop.json`（仅按 target 复核清理本实例 execution-scoped 文件），消除读后删除窗口。协作契约：凡通过 AEP API 的写入者均受 `stop.lock` 串行化；绕过该锁的第三方写入不在保证范围（docstring 如实说明）。
  - **测试与卫生**：test_22 重写覆盖碰撞路径、目标复核、他人请求文件不可删、独占创建、shutdown 不触碰旧 marker、锁内消费删除、持锁期间写线程阻塞/释放后继续；test_23 改为验证锁内消费时非协作字节变化跳过并保留文件、归档自动建目录与 `PermissionError` 安全；test_24 `finally` 同时清理本地 `proc` 与 `inner_pid`；test_16b 清理已改为本地 `proc` 无条件 `kill()+wait()`（源码随 R9 复审包提交）。
- **门禁实测**：11 文件扩展回归（既有测试零修改）`324 passed, 110 subtests passed in 105.80s`（R8 基线 324P 持平；既有 `test_coord_supervisor.py` 旧 marker 消费测试在锁协议下通过），日志 `WP0_WP1_TEST_GATE_R9_20261225.log`。仍未 push、未 merge、未打 tag、未替换线上 v0.7.29 实例。
