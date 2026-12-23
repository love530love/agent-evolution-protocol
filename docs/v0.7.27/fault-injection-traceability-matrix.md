# v0.7.27 故障注入与风险需求追溯矩阵（实施版）

**状态**：IMPLEMENTED（FI-01..FI-09 已实现并通过回归；FI-10 为资产治理契约，待独立 verifier 复核）
**日期**：2026-12-23
**来源**：ChatGPT 两轮裁定 + Google AI Mode 两轮答复，经交叉对齐达成统一；证据由 workbuddy 实施并回写。

## 统一原则

1. Google 的 FI-01..FI-10 覆盖 v0.7.27 主要故障场景；ChatGPT 的 Q-01..Q-06 / D-01..D-05 保留为**风险需求编号**，不因场景相似而自动关闭。
2. 每条需求建立「需求编号 → 故障注入用例 → 预期状态 → 证据引用」追踪链；独立 verifier 复核后方可关闭。
3. 故障注入通过 ≠ 业务语义正确；无 ground-truth 的行为对比必须标注 `behaviorally_supported != semantically_verified`。
4. 证据状态四分法不得混用：本地已验证 / 已提交到分支 / 已合并远端 / 已进入发布版本。

## 主矩阵（10 条必测核心集合 + ChatGPT 四项边界补全）

| FI 编号 | 所属模块 | 覆盖风险需求 | 故障注入场景 | 唯一验收判定标准 | 证据引用 |
|---|---|---|---|---|---|
| FI-01 | TASK-007 pwsh7 | 运行时依赖缺失 | 隐藏 `pwsh.exe`，仅留 5.1 | Fail-Closed 报 `PWSH7_MISSING`，严禁静默降级；调用点静态审计 + 实机 `$PSVersionTable.PSVersion.Major == 7` | `tests/test_powershell7_resolver.py`（`test_fi01_fail_closed_when_only_windows_powershell_51_exists`, `test_fi01_call_site_coverage_audit_is_clean`, `test_verify_pwsh7_checks_real_major_version`）；实机 `verify_pwsh7` ok=true |
| FI-02 | TASK-008B Quota | Q-01 + 并发幂等(A) | 同一 `event_id` 顺序 3 次 + 并发 3 次 + 跨进程重放 + ACK 丢失崩溃 | 恰好 1 次有效 failover；`DISPATCH_RESERVED` 先于回调持久化；`OUTCOME_UNKNOWN` 不重派；检查点与 fencing token 一致 | `tests/test_quota_failover.py`（`test_fi02_sequential_triplicate_produces_one_failed_over`, `test_fi02_concurrent_triplicate_produces_one_failed_over`, `test_fi02_fi04_crash_after_checkpoint_before_dispatch_resumes_at_most_once`, `test_fi02_ack_lost_marks_outcome_unknown_and_never_redispatches`, `test_fi02_cross_process_replay_is_at_most_once`） |
| FI-03 | TASK-008B Quota | Q-02 + Q-03 + 生命周期分离(B) | OCR 低置信度文本、`RATE_LIMITED`、`AUTH_FAILED`、`TRANSIENT_ERROR`、`UNKNOWN`、`NO_HEARTBEAT` | 低置信度/UNKNOWN/限流/鉴权失败仅审计；不升级 `QUOTA_EXHAUSTED`；`quota_exhausted` 与 `no_heartbeat` yield_reason 独立 | `tests/test_quota_failover.py`（`test_fi03_signal_normalisation`, `test_fi03_audit_only_signals_do_not_failover`, `test_fi03_yield_reasons_remain_distinct`） |
| FI-04 | TASK-008B Failover | Q-04 | 写入 checkpoint 后模拟候选唤醒失败 | 任务状态与交接快照完整可恢复，不丢进度，不重复接管；`dispatch_once` 可恢复且最多一次 | `tests/test_quota_failover.py::test_fi02_fi04_crash_after_checkpoint_before_dispatch_resumes_at_most_once` |
| FI-05 | TASK-008B Fencing | Q-05 + D-05 | 切换指挥官递增 `fencing_token` 后，旧执行者延迟苏醒写 `task_state` | `StaleFencingToken` (`STALE_FENCING_TOKEN`) 拦截，磁盘状态字节零变化，写入审计 | `tests/test_quota_failover.py::test_fi05_stale_fencing_token_rejected_and_disk_unchanged` |
| FI-06 | TASK-009 Local Brain | 超时 + 权限隔离(C) | 真实 Qwen3-0.6B；启动超时；推理 >15s；输出 shell/工具调用/改 Claim；UNKNOWN_OPERATION | 双预算分离且超时杀子进程回退（`fallback_used: true`）；`advisory_only: true` / `execution_started: false`；`UNKNOWN_OPERATION` 入 `unknowns`；副作用 spy 与 coordination root 快照零变化；`FI06_EXECUTION_SENTINEL` 不出现在输出 | `tests/test_local_brain_advisory.py`（6 项 + 3 项补充）；`docs/v0.7.27/evidence/fi06a-real-qwen.json`（`status=MODEL_ADVISORY, fallback_used=false, model=Qwen3-0.6B`） |
| FI-07 | TASK-010 Dispatch | D-01 + D-04 | 派工超时/唤醒异常 + 多次 coordinator tick | 每事件最多一次自动 dispatch；`fire_stopped: true`，`NEEDS_HUMAN_ATTENTION`，绝不无限重试 | `tests/test_bounded_dispatch.py::test_fi07_wake_timeout_and_multi_tick_fire_stopped_without_infinite_retry` |
| FI-08 | TASK-010 Dispatch | Q-06 + D-02 + 通知语义(D) | 候选池耗尽/无额度、通知失败、多 tick | `NEEDS_HUMAN_ATTENTION` + 单次托盘通知；通知失败不回滚状态、不重复派发、不重复通知 | `tests/test_bounded_dispatch.py`（`test_010_exhausted_candidates_and_repeated_tick_never_wake`, `test_fi08_notification_failure_does_not_rollback_or_redispatch`, `test_010b_duplicate_notification_and_failure_are_single_and_non_blocking`） |
| FI-09 | TASK-010 Routing | D-03 | 候选节点能力标签与任务要求不兼容 | 路由层直接跳过，严禁仅因有额度就强行派工 | `tests/test_bounded_dispatch.py::test_fi09_capability_mismatch_candidates_are_skipped` |
| FI-10 | Harness Assets | C2/C7 资产治理 | 提交削弱 C2 护栏提案；C7 脚本修改后探针非零退出 | C2 弱化入口直接拒收；C7 按上一版 SHA-256 快照原地回滚；哈希绑定审批/差异/安全审查 | `docs/v0.7.27/C2-C7-asset-governance-contract.md`（契约已落盘；代码层待独立 verifier 与资产治理入口落地后关闭） |

## D-01..D-05 关闭条件

- D-01 → FI-07 通过 + 独立 verifier
- D-02 → FI-08 通过 + 独立 verifier
- D-03 → FI-09 通过 + 独立 verifier
- D-04 → FI-07 通过 + 独立 verifier
- D-05 → FI-05 通过 + 独立 verifier

## 当前禁止项（实施阶段）

- 不修改 `runtime/ledger.py`、不建第二套锁、不放宽 `safety_gate`。
- 不开放生产级自动派工；010 默认 `record_only` sink，真实 wake 仅在 B 阶段隔离测试环境显式启用。
- 不将 Local Brain 接入执行链路；`recommended_actions` 仅作展示与人工决策。
- 未审批不写入正式治理资产（C2/C7）。
