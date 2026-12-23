# TASK-004 Timeout Artifact Recovery 设计冻结（v0.7.26）

- 基线：`origin/main` @ `7f41422`（TASK-003 合并后），分支 `feature/v0.7.26-task-004`
- 规格：`docs/coordination/V0_7_26_SPEC.zh-CN.md` §6
- 实现：`src/agent_evolution_protocol/coordination/timeout_recovery.py`（`aep-timeout-recovery-v1`）
- 测试：`tests/test_timeout_recovery.py`（84 tests + 28 subtests）
- 接线：`wake_daemon.py`（`DELIVERY_TIMEOUT` 分类 + claim clamp 共享）、`coord_supervisor.py`（子进程创建时间 / 句柄来源 / 终止白名单与审计）、`cli.py`（只读 `coord-timeout-recovery`）

## 1. 状态机（严格转移表）

```text
RUNNING ──detect_timeout──▶ TIMEOUT_DETECTED ──begin_reconciliation──▶ RECONCILING
RECONCILING ──conclude_reconciliation──▶ TIMEOUT_WITH_ARTIFACTS
                                       ├─▶ TIMEOUT_NO_ARTIFACTS
                                       └─▶ WAITING_FOR_TERMINATION ──require_fencing──▶ FENCING_REQUIRED
```

- 只允许上表箭头；终态（`TIMEOUT_WITH_ARTIFACTS` / `TIMEOUT_NO_ARTIFACTS` / `FENCING_REQUIRED`）不可再迁移。
- `detect_timeout` 同 kind 重复事件幂等（不改历史）；`begin_reconciliation` 重复调用幂等。
- `conclude_reconciliation` 分支优先级：
  1. `termination_confirmed is not True and handle_writable is not False` → `WAITING_FOR_TERMINATION`（`EXECUTION_STILL_RUNNING`）；此时若传入 harvest → `HarvestInvalid(EARLY_HARVEST_FORBIDDEN)`（「仅当原进程已终止或句柄判定不可写时才可提前收割」）。
  2. 已隔离（终止确认或句柄不可写）→ 必须携带 harvest；`complete=true` → `TIMEOUT_WITH_ARTIFACTS`，否则 `TIMEOUT_NO_ARTIFACTS`（`reason_code` 为首个不完整原因，如 `MANIFEST_INCOMPLETE` / `NO_ARTIFACTS` / `INDEPENDENT_VERIFICATION_FAILED` / `FILES_STILL_CHANGING` / `RESIDUAL_PROCESSES`）。
- `TIMEOUT_WITH_ARTIFACTS` / `TIMEOUT_NO_ARTIFACTS` 记录恒为 `verified=false`、`requires_evidence_gate=true`；`validate_record` 拒绝任何 `verified=true` 或状态/harvest 不一致的伪造记录（`HISTORY_STATE_MISMATCH` / `HARVEST_INVALID` / `ARTIFACTS_STATE_WITH_INCOMPLETE_HARVEST` 等）。

## 2. 三类超时（按归属，不按耗时猜）

| kind | owner | 默认/范围 | 证明语义 |
|---|---|---|---|
| `DELIVERY_TIMEOUT` | `adapter_subprocess` | 60s | 只证明投递调用结束；不证明子任务/执行者结束 |
| `AGENT_EXECUTION_TIMEOUT` | `claim_deadline` | 默认 600s，clamp 30..86400 | 仅账本观察；执行者可能仍在写，直到终止或 fencing |
| `ARTIFACT_RECONCILIATION_TIMEOUT` | `artifact_harvest` | 120s（新增） | 锚定 ledger/evidence 收割计时，不挂 adapter 子进程 |

- 全部 kind 的 `proves_subtask_ended` / `proves_executor_stopped` 恒为 `false`。
- 未知 source/kind 一律 fail-closed（`InvalidTimeoutKind`）。

## 3. 终止白名单

- 允许：`created_by_current_execution=true` 且 `execution_id == 当前执行` 且 `handle_source ∈ {supervisor_process_handle, process_group, job_object}` 且 `identity_verified=true`（PID + 进程创建时间 `process_identity.verify_precise`）且强杀前 `grace_elapsed=true` 的进程树；Windows `taskkill /PID <pid> /T /F`，POSIX `killpg SIGKILL`。
- 拒绝：`NAME_SIMILARITY_FORBIDDEN`、`NOT_CREATED_BY_THIS_EXECUTION`、`NO_HANDLE_HELD`、`PROCESS_IDENTITY_UNVERIFIED` / `PROCESS_IDENTITY_MISMATCH`、`GRACE_NOT_ELAPSED`、`INVALID_TARGET`。
- 桥接桌面客户端 / 桌面软件：`DESKTOP_CLIENT_LEASE_ONLY`（action=`RELEASE_LEASE_AND_HANDOVER`），永不终止，只释放租约并转交。
- 每次终止记录：`pid`、`ppid`、`command_line`、`handle_source`、`execution_id`、`process_started_at`、`at`、`exit_code`、`forced`、`wait_seconds`、`authorized`、`reason_code`、`command`。
- 接线：`coord_supervisor._stop_child` 优雅停止与强杀均过白名单；句柄级优雅停止 `proc.terminate()` 直接作用于本 supervisor 持有的 `Popen` 对象（不按 PID 查身份），身份不可验证时仍执行，审计标记 `fallback="handle_terminate"`；宽限后强杀决策被拒则回退句柄级 `proc.kill()`（`forced=true`、`fallback="handle_kill"`），绝不跳过优雅停止；`wait_seconds` 用 `_clock()` 实测而非 grace 配置值；子进程行记录 `command_line` / `process_started_at` / `handle_source`，supervisor 行记录 `execution_id`。

## 4. 收割记录（`aep-timeout-harvest-v1`）

字段：`run_id`、`task_id`、`round_id`、`attempt_id`、`collected_at`、`workspace_root`、`files_changing`、`residual_processes`、`workspace_diff`、`logs`（路径/存在/字节/SHA-256）、`exit_status`、`manifest`（`artifact_manifest.build`，SHA-256 + 字节 + 相对路径）、`independent_verification`（独立二次校验：`artifact_manifest.verify` 或注入校验器，含 `ok` / `failures` / `checked` / `method` / `at`）、`incomplete_reasons`、`complete`、`recovered_artifacts_are_not_success=true`。

- `complete` 由 `harvest_incomplete_reasons` 重算，`validate_harvest` 拒绝 `complete` 与重算不一致的伪造记录（`HARVEST_COMPLETENESS_MISMATCH`），并校验与 recovery record 的 task/round/attempt/run 关联（`HARVEST_ASSOCIATION_MISMATCH`）。
- 验证边界：`validate_harvest` 是纯策略校验（不读盘、不复算 SHA-256），磁盘哈希复验由采集端 `collect_harvest`（默认 `artifact_manifest.verify`，可注入校验器）完成；伪造 `complete=true` + `independent_verification.ok=true` 的结构化 harvest 无法通过「采集端写盘 + enforced fencing 持久化 + Evidence/Claim Gate」链条，且 `evaluate_recovered_result` 绝不因 harvest 单独置 `verified=true`。
- `files_changing` 通过构建前后文件 stat 对比检测（可注入 `settle_seconds` / `sleep`）；`workspace_diff` 可用注入 git runner 采集，失败只降级为 `available=false`，不冒充完整。

## 5. Fencing 与恢复结果判定

- 每 attempt 有单调递增 `fencing_token` / `generation`；`issue_replacement_fence` 仅允许 `FENCING_REQUIRED` 且新 token/generation 严格大于旧值，已有 replacement fence 时不得降级（低于已签发值抛 `FENCING_TOKEN_NOT_MONOTONIC` / `GENERATION_NOT_MONOTONIC`）。
- `validate_record` 按 `ALLOWED_TRANSITIONS` 逐步重放 `history` 链（拒绝跳步/终态重入 `HISTORY_INVALID_TRANSITION`），非 RUNNING 必须有 `timeout_kind`（`MISSING_TIMEOUT_KIND`），终态必须 `isolated=true` 且 `termination_confirmed=true or handle_writable=false`（`ISOLATION_PROOF_MISSING`），非终态不得 `isolated=true` 或带 harvest。
- 清理写操作前必须 `require_cleanup_fence`（`state_store.evaluate_fence` 强制 `mode="enforced"`）；`write_record` 先校验 fence 与记录 task/attempt/run/token 一致，再走 `state_store.write_json_state`（domain=`state`，enforced）。旧 token / 结束 attempt / 不可验证 ledger 均拒绝并写入 `recovery/audit.jsonl`（`written=false`）。
- 重新派工：`can_dispatch_replacement` 要求恢复已收敛且已隔离（终止确认或句柄不可写），或 `FENCING_REQUIRED` 已签发严格更大的 replacement fence；未确认终止/隔离前拒绝（`OLD_EXECUTOR_NOT_ISOLATED` / `FENCING_NOT_ISSUED`），且新 token/generation 必须严格递增。
- 恢复结果：`evaluate_recovered_result` 组合 TASK-002 Evidence Gate 与 TASK-003 Claim Gate：
  - `TIMEOUT_NO_ARTIFACTS` / 未收敛 → 不可恢复；
  - 无 gate → `PENDING_EVIDENCE_GATE`（`verified=false`）；
  - gate 非 `VALID` 或 legacy → `REJECTED`；
  - gate `VALID` 无正式 claim → `EVIDENCE_VALID_PENDING_CLAIM`（`verified=false`）；
  - claim 的 execution 为 `TIMEOUT` → `CLAIM_CONTRADICTED`（`verified=false`）；
  - 仅当 gate `VALID` + 关联匹配（task/round/attempt/run）+ Claim Gate `CONSISTENT` 的成功声明才 `VERIFIED`。
  - 迟到/跨轮结果（subject 或 gate 的 run/round/task/attempt、或 `evidence_ref` 的 run/task/attempt、或 claim/execution 的 `task_id` 不匹配）→ `REJECTED` / `RESULT_ASSOCIATION_MISMATCH`（`detail` 标注具体字段）；不会重开 `CONVERGED_DONE` 或污染新 round（沿用 TASK-003 的 round staleness/sticky 规则）。
- 外部副作用不承诺 exactly-once：`SIDE_EFFECT_SEMANTICS="NOT_EXACTLY_ONCE"` 写入每条 recovery 记录与恢复结果；超时可能发生在副作用之后，重试/清理动作以 `idempotency_key(task/round/attempt/run/action/target)` 记入 action ledger（沿用 ledger `idem_key` 与 `wake_event_fence` 的 at-most-once 语义）去重，绝不因超时推断「未执行」。

## 6. 接线与 CLI

- `wake_daemon._adapter_transport`：捕获 `subprocess.TimeoutExpired`，返回 `status=FAILED` + `timeout_kind=DELIVERY_TIMEOUT` + `timeout_seconds=60` + `delivery_call_ended=true` + `subtask_ended=false` + `input_attempted=true`；路由层据此判 `UNCERTAIN` 且事件 fence 阻止重放（实测 1 次调用）。
- `wake_daemon.claim_deadline`：改用 `timeout_recovery.clamp_claim_timeout`，与策略层共用 30..86400 规则。
- `coord_supervisor`：见 §3；既有 `component_stopping` / `component_stopped` / `forced` 断言保持兼容。
- CLI：`aep coord-timeout-recovery --action classify|show|list`（只读；已登记 `READ_ONLY_COMMANDS`；skill manifest 143 命令 / 107 documented / 36 undocumented）。

## 7. 验收测试映射

- 状态机与伪造拒绝：`TestStateMachine`、`TestRecoveredResultGate.test_forged_record_state_or_harvest_is_rejected`
- 三类超时语义：`TestTimeoutClassification`
- 收割与故障注入（缺失/篡改/仍在变化/残留进程/伪造 complete/关联不匹配）：`TestHarvestCollection`
- 终止白名单与审计：`TestTerminationWhitelist`
- Fencing（旧 token、fence 不匹配、不可验证 ledger、真实 ledger A1→A2 交接）：`TestFencedPersistence`
- 重新派工单调性：`TestReplacementDispatch`
- 恢复结果与 Evidence/Claim Gate 组合：`TestRecoveredResultGate`
- 运行时接线（adapter 超时不重放、claim clamp、supervisor 优雅/强杀审计）：`TestWiring`
- CLI 只读面：`TestCliSurface`

## 8. 独立复核闭环

- 独立 verifier（只读审查）：「无 High 发现；4 个 Medium + 1 Low/Medium 测试缺口」；4 个 Medium 全部修复并补回归测试：
  1. `evaluate_recovered_result` 比对 claim/execution 的 `task_id`，`_gate_association_mismatch` 补 `evidence_ref.task_id`/`attempt_id`；
  2. `issue_replacement_fence` 禁止降级已签发 replacement fence；
  3. `validate_record` 重放 `history` 严格转移链并校验 timeout_kind / isolation proof；
  4. `coord_supervisor._stop_child` 身份不可验证时仍执行句柄级优雅停止与回退强杀，实测 `wait_seconds`，审计保留 `fallback` 与 `authorized=false`。
- Low/Medium 缺口：已补上述 4 项回归测试 + supervisor 真实 `Popen` 身份不可验证回退测试；`validate_harvest` 的磁盘哈希复验边界按 §4 记录（纯策略层不读盘，采集端复验 + enforced fencing + Evidence/Claim Gate 三层防护）。
- 对抗性 self_critic 子代理因额度耗尽（HTTP 429）未返回最终报告；其已完成的探针复现了 `validation` 拒绝伪造 history 链（`HISTORY_INVALID_TRANSITION` / `MISSING_TIMEOUT_KIND` / `ISOLATION_PROOF_MISSING`），未发现新绕过。
- 全量回归额外发现并修复：`wake_daemon` 在 `importlib.util.spec_from_file_location` 直接源码加载模式（旧测试 `test_realtime_collaboration.py`）下相对导入 `timeout_recovery` 抛 `ImportError` → 新增 `_load_timeout_recovery()` 兼容包导入与直接源码加载两种模式，并补 `test_wake_daemon_direct_source_loader_supports_claim_deadline` 回归测试。
