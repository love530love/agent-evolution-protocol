# AEP v0.7.28 — IRAC 独立评审与对抗性共识契约

> 适用范围：可选只读评审层。基于 v0.7.27（4f2acd9）两轮外部 AI 协商交叉对齐：
> - Google AI Mode：GO，TASK-011~013（`role_write_guard` + `blind_council.py` + 分歧矩阵 + 单写者）；
> - ChatGPT：GO（有条件），TASK-028A~028F（`ReviewEnvelope` / `artifact_hash` / `Evidence Independence` / `INCOMPLETE != PASS`）。
>
> 原文思路「按流程分工，而非按工种分工」的 5 岗（总管家 / 资料员 / 顾问 A / 顾问 B / 审阅员）被吸收为**逻辑职责**，不新增常驻进程、不新增执行状态机、不新增锁。

## 1. 真增量 vs 已覆盖

| 维度 | AEP v0.7.27 现状 | v0.7.28 增量 | 裁定 |
|---|---|---|---|
| 唯一写入者 | `commander`/`executor` + `ExecutionFenceContext` | `role_write_guard` 拦截只读流程岗位；`leader` 不得绕过 Executor 的 fence | 真增量（Google TASK-011 / ChatGPT TASK-028A） |
| 背靠背双顾问 | `subagent_fanout` 单会话内文本契约；`coord-adversarial` 串行哈希链恰为反隔离 | `ReviewEnvelope` L2 独立输入包，A/B 共享同一原始资料快照，互不可见对方输出 | 真增量（Google TASK-012 / ChatGPT TASK-028B） |
| 审阅员盲审 | `catfish` 事后证伪，未屏蔽过程辩解 | 白名单仅含原始需求 + 验收约束 + 成品 + 验证材料，拒绝顾问结论/leader 结论/自评 | 部分增量（ChatGPT TASK-028C） |
| 分歧保留 | 收敛门偏向 CONVERGED_DONE | 确定性分歧矩阵 + 保守合取裁定，禁止多数票自动通过 | 真增量（ChatGPT §7） |
| 角色→模型路由与预算 | `coord-provider-catalog`、`quota_failover`、Qwen3-0.6B | 本版只做 `model_provider` 与 `independence_degraded` 记录，不自动选模型/不计成本 | 明确不做（P2 以后） |

## 2. 硬边界（禁止范围）

- 不新增执行状态机 / 第二套锁 / 修改既有 ledger；可选落盘仅走 `state_store.write_json_state`（现有 `state_lock`）。
- 不改 `bounded_dispatch` 白名单，不新增自动派工入口，不因评审 PASS 自动启动生产任务。
- 所有评审输出 `advisory_only=true`、`execution_started=false`、`automatic_execution_authorization=false`。
- 唯一受控写入权仍属于 `ExecutionFenceContext` 约束的 Executor 路径；`leader` 只是协调与授权入口，直接写入需携带有效 fence，否则 `LEADER_WRITE_REQUIRES_FENCE`。
- Qwen3-0.6B 只做低成本初步建议，不替代顾问/盲审结论，不触发执行。

## 3. 核心数据结构与模块

- `coordination/role_write_guard.py`：`FLOW_ROLES` 五岗、`READ_ONLY_FLOW_ROLES`、`ROLE_READ_ONLY_VIOLATION`、`LEADER_WRITE_REQUIRES_FENCE`；默认 `single_writer_mode=false` 完全惰性。接入 `safety_gate.evaluate_role_write` 与 `policy_executor.PolicyExecutor(actor_role=..., single_writer_mode=..., coord_root=..., fence=...)`。
- `coordination/roles_scaffold.py`：`read_flow_policy(root)` 读取 `shared/roles.json` 可选 `single_writer_mode` 与 `flow_roles`。
- `coordination/blind_council.py`：
  - `ReviewEnvelope`（`review_id` / `run_id` / `fence_token` / `source_hash` / `artifact_hash` / `role` / `model_provider` / `prompt_version` / `input_scope` / `output_schema` / `execution_started=false` / `created_at` / `input_payload` / `envelope_hash`），顾问不可修改绑定字段；
  - `source_snapshot` / `artifact_snapshot` / `validate_researcher_facts`（事实与观点分离，F03）；
  - `build_envelopes` + `assert_independence`：L2 隔离、`ADVISOR_INPUT_KEYS` 对称、`REVIEWER_INPUT_KEYS` 白名单与 `FORBIDDEN_REVIEWER_KEYS` 黑名单；
  - `submit_review` / `divergence_matrix` / `verify_artifact_hash` / `final_verdict`；
  - `write_record` 可选记录模式；`coord-blind-council` CLI（`envelopes` / `role-guard` / `verify-hash`）。
- 顾问/审阅员结构化 verdict：`PASS` / `CONDITIONAL` / `BLOCK` / `INSUFFICIENT_EVIDENCE`。
- 最终四态：`PASS` / `PASS_WITH_FINDINGS` / `BLOCKED` / `INCOMPLETE`。**`INCOMPLETE` 绝不解释为 `PASS`**。

## 4. 保守合取裁定规则

1. `artifact_hash != current_artifact_hash` → `BLOCKED`（TOCTOU / F07）。
2. `fence_ok=false` → `BLOCKED`（T11 / 旧 Agent 迟到结果）。
3. 任一顾问/审阅员缺席或 `QUOTA_*` / `AUTH_FAILED` / `OFFLINE` → `INCOMPLETE`（F05 / T05 / T06）。
4. 任何一方 `BLOCK` 或 `HIGH` finding → `BLOCKED` 或 `PASS_WITH_FINDINGS`（HIGH 需人工/更高层复核，不得自动通过）。
5. 分歧保留（`conflicts`），不投票；一致但证据不足 → `INCOMPLETE`（T04）。
6. 同源证据 / 同 Provider → `evidence_independence_degraded=true` / `independence_degraded=true`，不包装成独立多模型意见（F02）。
7. `leader_summary` 独立保存，永不覆盖原始 submission；`original_submissions_preserved=true`（F10）。

详见 `docs/v0.7.28/traceability-matrix.md`。

## 5. 双方复核条件闭合（CONDITIONAL → 条件闭合）

两位外部 AI 对本实现的复核均为 `CONDITIONAL`（非 BLOCK，亦未直接给 PASS）。按条件逐条闭合：

| 来源 | 条件 | 闭合实现 | 测试 |
|---|---|---|---|
| Google ① | 匿名/未声明或旧称角色在单写者模式下必须 fail-closed | `check_role_write` 在 `single_writer_mode=true` 下对空/未知角色拒绝；任何写操作无有效 fence 一律拒绝（`LEADER_WRITE_REQUIRES_FENCE` / `FENCE_REQUIRED_FOR_WRITE`） | `test_at01_undeclared_or_legacy_role_fails_closed_in_single_writer_mode`, `test_at04_cross_task_fence_rejected` |
| Google ② | shell/执行类动作同样拒绝 | `is_write_like` 对非白名单操作 fail-closed；`policy_executor` 在 `bash` 名称层先拒绝，且只读角色任何非读操作触发 `ROLE_READ_ONLY_VIOLATION` | `test_at02_read_only_role_blocks_shell_and_execution_actions` |
| Google ③ | Reviewer 路径白名单拒绝 `coordination/` 治理目录 | `assert_allowed_read_path` 拒绝 `coordination` / `approvals` / `evolution` / `task_states` / `private_conversations` / `messages` / `presence` / `evidence` / `.aep` 与 `..` 穿越、越界路径 | `test_google_g3_reviewer_path_whitelist_rejects_governance_dirs` |
| Google ④ | 二次 `artifact_hash` 在 `state_lock` 临界区内复算并原子落盘 | `finalize_verdict` 在 `with state_store.state_lock(root, domain="state")` 内复算当前哈希、调用 `final_verdict` 并 `write_record` | `test_google_g4_finalize_verdict_rechecks_hash_inside_state_lock` |
| ChatGPT 2.1 | 显式白名单投影 + 递归泄漏检查 | `build_reviewer_input` 显式构造新对象；`_scan_forbidden` 递归扫描嵌套 dict/list/字符串中的禁用键与治理路径 | `test_at06_at07_nested_reviewer_leak_detection` |

## 6. 仍须如实披露的边界（不冒充 OS 级沙盒）

- **AT02/AT03/AT10 进程级绕过**：`role_write_guard` 是声明式逻辑门禁，依赖调用方经 `PolicyExecutor` / `safety_gate.evaluate_role_write` 传入真实角色身份；它**不能**阻止一个不遵守协议的进程直接 `open()` / `os.replace()` 写文件，也不能阻止外部进程绕过 `state_lock` 修改成品。`state_lock` 只协调遵守该锁协议的参与者。这属于 L2 逻辑隔离，不是 L3 系统级沙盒。
- **AT04/AT05 身份真实性**：`fence_token` 校验基于受控端传入的 `ExecutionFenceContext`；若上层身份冒用或跨任务传递有效 fence，需由既有 ledger/fence 权威层拦截（v0.7.28 不新增身份认证机制）。
- **数据来源可追溯**：递归键扫描与路径白名单降低泄漏风险，但不能替代对 Reviewer 全部输入字节级来源的独立审计；人工/上层复核仍必要。
- 因此本版结论为 **条件闭合，按只读评审层可用**，不宣称「OS 级安全边界完全验收通过」。
