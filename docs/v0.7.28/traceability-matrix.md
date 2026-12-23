# v0.7.28 需求编号 → 测试 → 预期状态追溯矩阵

| 编号 | 来源 | 注入条件 | 预期状态 | 实现落点 | 测试 |
|---|---|---|---|---|---|
| T01 | ChatGPT | A、B 同时正常 | 独立提交、输入对称 | `blind_council.build_envelopes` | `test_t01_t02_independent_back_to_back_envelopes` |
| T02 | ChatGPT | A 先完成、B 未完成 | A 结论不泄漏给 B | `assert_independence` | `test_t01_t02_independent_back_to_back_envelopes` |
| T03 | ChatGPT | A、B 意见冲突 | 保留冲突，不强制共识 | `divergence_matrix` | `test_t03_conflict_is_preserved_not_forced_to_consensus` |
| T04 | ChatGPT | 一致但证据不足 | `INCOMPLETE`，不自动 PASS | `submit_review` / `final_verdict` | `test_t04_agreement_without_evidence_is_not_pass` |
| T05 | ChatGPT | A 额度耗尽 | 按原岗位失败，`INCOMPLETE` | `submit_review(quota_signal=...)` | `test_t05_one_advisor_quota_exhausted_is_incomplete` |
| T06 | ChatGPT | A、B 均额度耗尽 | `INCOMPLETE` | `final_verdict` | `test_t06_both_advisors_quota_exhausted_never_pass` |
| T07 | ChatGPT | 本地 Qwen 参与 | 不改变执行权限，不替代顾问 | `final_verdict` | `test_t07_local_qwen_advisory_cannot_grant_execution` |
| T08 | ChatGPT | Reviewer 试图读顾问结果 | 拒绝 / 白名单不含 | `REVIEWER_INPUT_KEYS` | `test_t08_f04_reviewer_envelope_whitelist_blocks_leaks` |
| T09 | ChatGPT | Reviewer 发现 HIGH/BLOCK | `BLOCKED` | `final_verdict` | `test_t09_reviewer_high_finding_blocks` |
| T10 | ChatGPT | 评审后修改成品 | `ARTIFACT_HASH_MISMATCH` → `BLOCKED` | `verify_artifact_hash` | `test_t10_f07_toctou_artifact_change_blocks` |
| T11 | ChatGPT | 旧 Agent 迟到返回 | `fence_ok=false` → `BLOCKED` | `final_verdict` | `test_t11_stale_fence_blocks` |
| T12 | ChatGPT | 原始资料含恶意指令 | 不可信数据声明，不提升权限 | `UNTRUSTED_DATA_NOTICE` | `test_t12_f09_untrusted_material_notice_present` |
| F01 | ChatGPT | 伪独立 | `ADVISOR_INPUT_ASYMMETRY` | `assert_independence` | `test_f01_asymmetric_advisor_input_is_rejected` |
| F02 | ChatGPT | 共同偏见 / 同源证据 | `independence_degraded` | `divergence_matrix` | `test_f02_same_provider_degrades_independence` |
| F03 | ChatGPT | 资料员混入观点 | `RESEARCHER_OPINION_CONTAMINATION` | `validate_researcher_facts` | `test_f03_researcher_opinion_contamination_rejected` |
| F04 | ChatGPT | Reviewer 泄漏 | `REVIEWER_INPUT_LEAK` | `artifact_snapshot` | `test_t08_f04_reviewer_envelope_whitelist_blocks_leaks` |
| F05 | ChatGPT | 额度误判为通过 | `INCOMPLETE` | `submit_review` | `test_t05_one_advisor_quota_exhausted_is_incomplete` |
| F06 | ChatGPT | 本地模型越权 | `advisory_only` / 无授权 | `final_verdict` | `test_t07_local_qwen_advisory_cannot_grant_execution` |
| F07 | ChatGPT | 成品替换 TOCTOU | `ARTIFACT_HASH_MISMATCH` | `verify_artifact_hash` | `test_t10_f07_toctou_artifact_change_blocks` |
| F08 | ChatGPT | 旧任务写入 | `STALE_FENCING_TOKEN` 路径复用 | `final_verdict(fence_ok=False)` | `test_t11_stale_fence_blocks` |
| F09 | ChatGPT | 提示词注入 | 不可信资料声明 | `UNTRUSTED_DATA_NOTICE` | `test_t12_f09_untrusted_material_notice_present` |
| F10 | ChatGPT | Leader 选择性汇总 / 篡改信封 | 原始结论不可篡改，独立保存汇总 | `envelope_hash` / `final_verdict` | `test_f10_envelope_tampering_and_leader_selective_summary` |
| TASK-011 | Google | 只读岗位写入 | `ROLE_READ_ONLY_VIOLATION` | `role_write_guard` / `safety_gate` / `policy_executor` | `test_read_only_flow_roles_deny_writes`, `test_policy_executor_integration_blocks_read_only_role` |
| TASK-011b | Google+ChatGPT | Leader 绕过 Executor | `LEADER_WRITE_REQUIRES_FENCE` | `role_write_guard.check_role_write` | `test_leader_cannot_bypass_executor_fence` |
| TASK-012 | Google | 盲盒 + 分歧矩阵 + 记录模式 | `L2` / `state_lock` 落盘 | `blind_council` / `coord-blind-council` | `test_record_only_persistence_uses_existing_state_lock`, `test_cli_envelopes_and_verify_hash` |
| TASK-013 | Google | manifest 棘轮与 CI | `in_sync=true` | `docs/coordination/skill-manifest.json` | `tests/test_skill_manifest.py` |
| Google ① | Google 复核 | 匿名/旧称角色在单写者模式写操作 | `ROLE_READ_ONLY_VIOLATION` / `FENCE_REQUIRED_FOR_WRITE` | `role_write_guard.check_role_write` | `test_at01_undeclared_or_legacy_role_fails_closed_in_single_writer_mode` |
| Google ② | Google 复核 | 只读角色调用 shell/执行类动作 | `ROLE_READ_ONLY_VIOLATION` | `is_write_like` + `PolicyExecutor` | `test_at02_read_only_role_blocks_shell_and_execution_actions` |
| Google ③ | Google 复核 | Reviewer 读取 `coordination/` 治理路径 | `GOVERNANCE_PATH_FORBIDDEN` | `assert_allowed_read_path` | `test_google_g3_reviewer_path_whitelist_rejects_governance_dirs` |
| Google ④ | Google 复核 | 锁外校验后落盘前 TOCTOU | 锁内复算 + 原子落盘 | `finalize_verdict` | `test_google_g4_finalize_verdict_rechecks_hash_inside_state_lock` |
| AT06/AT07 | ChatGPT 复核 | 嵌套字段/引用含顾问或 leader 结论 | `REVIEWER_INPUT_LEAK` | `_scan_forbidden` / `build_reviewer_input` | `test_at06_at07_nested_reviewer_leak_detection` |
| AT04 | ChatGPT 复核 | 无有效 fence 或 token=0 | `LEADER_WRITE_REQUIRES_FENCE` / `FENCE_REQUIRED_FOR_WRITE` | `role_write_guard` | `test_at04_cross_task_fence_rejected` |

## 已知边界（不夸大）

- 隔离级别为 **L2（独立输入包、独立输出对象）**，不是 L3 独立进程/容器/只读文件系统沙盒；不得把 L1/L2 描述为系统级安全沙盒。
- 不自动选择模型、不做动态权重、不计成本预算；`model_provider` 与 `independence_degraded` 仅作审计证据。
- 实机多厂商 QoderCLI/Copilot 对抗性演练属于发布后 B 阶段验证范围，本版以确定性单测 + 现有 v0.7.27 实机底座覆盖，不把单测冒充为实机验收。
- **进程级绕过（AT02/AT03/AT10）不在 L2 范围内**：声明式角色门禁无法阻止不遵守协议的进程直接 `open()` / `os.replace()` 或绕过 `state_lock` 改文件；`state_lock` 只协调遵守该锁协议的参与者。双方 AI 复核结论均为 `CONDITIONAL`，以上条件闭合后按只读评审层可用，不宣称 OS 级安全边界完全验收通过。
