# TASK-005 剩余 coordination 状态路径收口设计（v0.7.26）

- 基线：`origin/main` @ `a428e92`（TASK-004 合并后），分支 `feature/v0.7.26-task-005`
- 规格：`docs/coordination/V0_7_26_SPEC.zh-CN.md`（锁层级 L0–L3 + `foundation/io.write_json_atomic` + Windows 锁抖动重试）
- 权威入口：`src/agent_evolution_protocol/coordination/state_store.py`（`task_state_path` / `update_task_state` / `update_json` / `write_json_state`）
- 测试：`tests/test_state_store_convergence.py`（13 tests）
- 红线：不改 `runtime/ledger.py`、不建第二套锁系统、不重实现 Evidence/Claim/Convergence Gate、不重写 TASK-004 timeout recovery、不触碰源仓库 main WIP。

## 1. 审计结论

全量扫描 `src/agent_evolution_protocol/` 中所有 `task_states/<TASK>.json` 写入点，共 5 处：

| 写入点 | 原实现 | TASK-005 后 |
|---|---|---|
| `cli.coord_task_state` | `state_store.state_lock("state")` + `write_json_state`（TASK-001A commit 2 已迁移） | 保持 |
| `approvals._update_task_state` | `_atomic_write` + 模块自有 `approvals/.lock` | `state_store.update_task_state`（L3 锁内原子 RMW） |
| `evolution_loop._update_task_state_for_destruction` | `_atomic_write`（在 `evolution/.lock` L1 内） | `state_store.update_task_state`（L1→L3 合法嵌套） |
| `policy_executor.suspend_confirmation` | 裸读 + `os.replace`（无任何锁） | `state_store.update_task_state` |
| `bridge` `task-state` | 裸 `write()`（无任何锁，且 claim 检查在锁外有 TOCTOU） | `state_store.state_lock("state")` 内校验 claim + `write_json_state` |

## 2. 统一入口

新增 `state_store.task_state_path(root, task)` 与 `state_store.update_task_state(root, task, mutator, *, domain="state", fence=None, mode="compat", ...)`：

- 任务 ID 校验：`[A-Z0-9][A-Z0-9_-]{0,63}` + 保留文件名拒绝（与 `cli.valid_task` 一致），规范化为大写。
- `update_task_state` 委托 `update_json`：获取已注册 L3 `state` 锁（层级断言）、可选 `ExecutionFenceContext` 预检、锁内读取当前 JSON、调用 `mutator(data)`、`write_json_atomic`（唯一临时文件 + fsync + os.replace）、Windows 锁抖动有界重试；mutator 抛错则不写。
- 需要强 fencing 的调用方传 `fence` + `mode="enforced"`，旧 token 在写入前被拒（`StaleExecutionFence`）；默认 `mode="compat"` 保持 TASK-001A advisory 边界。

## 3. 锁顺序与死锁分析

- `state_store.LOCK_REGISTRY`：L0 `claims`、L1 `evolution`、L2 `liveness`、L3 `state`。`_check_order` 允许 L3 顶层获取，或嵌套在 `(1, evolution)` / `(1, evolution)→(2, liveness)` 内。
- `approvals.decide` 持有 `approvals/.lock`（模块自有 `workspace_lock`，不在 `state_store` 栈中）→ 调用 `update_task_state` 获取 L3 `state` 锁；反之没有任何路径持有 L3 `state` 锁再获取 `approvals/.lock`，无环。
- `evolution_loop` 在 `evolution/.lock`（L1）内调用 `update_task_state`（L3），符合既有 L1→L3 允许顺序；`state_store` 线程局部栈为空时 L3 顶层获取亦合法。
- `policy_executor` / `bridge` 此前无锁，现仅获取 L3 `state` 锁，不引入嵌套。

## 4. 验收测试（`tests/test_state_store_convergence.py`，13 tests）

- `TestUnifiedTaskStateEntryPoint`：task ID 校验/规范化；L3 锁下原子 RMW 与无 `.tmp` 残留；mutator 抛错不改文件；enforced fencing 在 mutator 前拒绝旧写；L1→L3 嵌套合法。
- `TestMigratedCallSites`：approvals / evolution destruction / policy_executor suspension / cli / legacy bridge 五个写入点均经 `state_store` 统一路径（spy 断言）；4 进程直接争用 L3 `state/.lock`（不经 `approvals/.lock`）无丢失更新、无临时文件残留；预检后任务态消失不伪造空对象；保留名 `CON` 不抛错不写盘。

## 5. 独立复核闭环

只读 verifier：无 High，2 Medium + 2 Low，全部修复并补回归测试：
- Medium：`approvals._update_task_state` 预检在锁外、文件消失时 `_mutate` 收到 `{}` 会伪造状态 → 在 L3 锁内复检 `path.is_file()`，缺失时抛内部哨兵异常中止写入；并发测试原被 `approvals/.lock` 串行化（假阳性）→ 改为 4 进程直接争用 L3 `state/.lock` 的 RMW 计数测试。
- Low：`bridge` claim 创建/释放不取 `state/.lock`（与 `cli.coord_task_state` 一致，非本任务回归，已记录）；调用方正则未排保留名 → `approvals._task_name` 与 `state_store.task_state_path` 统一使用 `_RESERVED_TASK_NAMES` 拒绝。
