# AEP v0.7.26 规格书（修订版 v4.1，QoderCLI 第三轮定向确认 APPROVE，已应用编辑性注记）

> 状态：v1 copilot 草案（基于不完整快照）→ v2 协调者整合修订 → QoderCLI 第一轮盲审（`REVISE_REQUIRED`，F1–F7）→ v3 吸收 → QoderCLI 第二轮复核（`REVISE_REQUIRED`：F1/F3/F4/F5/F6/F7 CLOSED，F2 PARTIAL + 新发现 N1–N5）→ 本 v4 吸收 N1–N5 → QoderCLI 第三轮定向确认 **`APPROVE`**（N1–N5 全 CLOSED，无新 Blocker/Major；报告：`QODER_INDEPENDENT_REVIEW.md`、`_v3.md`、`_v4.md`）→ 本 v4.1 应用其编辑性注记。基线实测结果见 §8.2。
> 引用约定：行号以 `clean_67dd117`（67dd117）为准，格式为「文件:起始-结束（符号名）」；行号是定位提示，实现以符号名为准。
> 目标版本：v0.7.26，定位「现有架构的协议补全与可靠性收口」，不是架构重建。  
> 修订链：copilot 草案 v1（`V0_7_26_SPEC.v1.copilot.zh-CN.md`）→ 协调者整合修订（本文件）→ QoderCLI 盲审（第一轮；有争议再做第二轮交叉核对）→ 冻结后落盘源仓库 `docs/coordination/V0_7_26_SPEC.zh-CN.md`。

## 0. 审计对象、完整性证明与证据纪律

### 0.1 审计对象（锁定）

- commit：`67dd117b4a4afbee59632f5e8e30709c273f76f8`（v0.7.25），`baseline/commit.txt`。
- tracked tree 清单：`baseline/source-tree-67dd117.txt`（`git ls-tree -r --name-only 67dd117`，1054 个文件）。
- 源仓库工作树状态：`baseline/source-worktree-status.txt`（4 个已跟踪文件被他人 WIP 修改 + 1 个未跟踪 `adapters/cli/gemini.py` + `runtime/` 运行时文件）。

### 0.2 两棵树的定位（不得混用）

| 树 | 来源 | 与 67dd117 比对（`baseline/snapshot-integrity.json`） | 用途 |
|---|---|---|---|
| `v0.7.26/clean_67dd117` | `git archive 67dd117 \| tar -x`（不触碰源仓库工作树） | **1054 / 1054 全部哈希一致**（按 `.gitattributes` 归一化 CRLF 后与 git blob 比对） | **唯一审计对象与唯一基线对象** |
| `v0.7.26/source_snapshot` | 源仓库工作树拷贝（首次复制被截断后已补全 tests 1748/1748） | 912 一致；**4 个文件不同 = 恰好是 4 个 WIP 文件**（`adapters/__init__.py`、`adapters/cli/__init__.py`、`adapters/cli/_common.py`、`tests/test_cli_adapters.py`）；138 个 tracked 文件未纳入拷贝（scripts/schemas/examples/templates 等非审计目录） | 仅作工作树参考，**不得作为审计结论或基线依据** |

### 0.3 撤销的 v1 误报（以 67dd117 为准）

- `tests/test_subagent_fanout.py` **存在**（10,639 B，在 67dd117 tree 中）；v1「快照不存在该文件」是快照复制截断所致。
- v1 的 `Ran 540 tests ... failures=20, errors=11, skipped=8` 是在截断且含 WIP 的快照上得到的**无效结果**，不得引用为基线。
- `tests/test_evolution_loop.py` 同样存在于 67dd117 tree；v1「快照缺失」结论撤销。

### 0.4 证据纪律（红线）

- 审计、基线、复核只读；**禁止** `git reset --hard`、`git clean -fdx`、自动安装/升级依赖、修改源仓库工作树或他人 WIP。
- 只用项目自带便携 Python：`v0.7.26/clean_67dd117/.tools/portable-python/python-3.13.12-win-amd64/python.exe`（该副本的 `python313._pth` 把 `src` 指向 clean 树，保证子进程也导入干净源码）；禁止系统级 Python。
- 每条结论必须有可复现命令或文件行号；未实测不得写成已实测；审计结论必须附带来源完整性证明（commit + tree 哈希 + 环境）。
- 基线若得不到 CHANGELOG 的 `3,476 passed / 12 skipped / 1 failed`，如实记录差异，**不得为匹配历史数字调整结果**。

### 0.5 独立盲审记录（QoderCLI，2026-12-21T03:40Z）

- 输入仅 `clean_67dd117` + 本规格书 v2；未读 v1 草案与 coordination/ 下任何结论；报告：`v0.7.26/QODER_INDEPENDENT_REVIEW.md`。
- Verdict：**`REVISE_REQUIRED`**，7 条 Finding（F1–F7），本 v3 逐条吸收：
  - F1（Major）§1 行号过期/偏移 → 已按 QoderCLI 实测重钉全部引用（符号名+行号，见 §1）。
  - F2（Major）扁平锁顺序与既有嵌套冲突（`evolution_loop.py:693` 持 `evolution/.lock` 时经 `release_claim` 再取 `liveness_sentinel._lock_path` 645-652/797）；5 处写入无锁；`cli.atomic_write` 固定 `.tmp` 竞态 → 见 §3.2 锁层级/锁顺序、§3.1 收口清单。
  - F3（Major）Evidence Gate 不能挂在无锁的 `record_agent_result` journal 追加上与持久化「同锁同原子边界」；`_event_verified` 对 truthy 字段即判 verified 构成 compat 绕过 → 见 §5.2（权威层改到 `process()` 的 `evolution/.lock` 事务内 + 入口前置校验 + 消费层按 manifest 重算）。
  - F4（Major）终止白名单与 `coord_supervisor._force_kill`（`taskkill /PID /T /F`、`killpg SIGKILL`）冲突；`ARTIFACT_RECONCILIATION_TIMEOUT` 无既有计时器 → 见 §6（显式把宽限期后的树/进程组强杀列入白名单；三类超时按归属拆分）。
  - F5（Minor）`ExecutionFenceContext` 只读桥接可行（`runtime/ledger.py:1482-1529` 只读 API）但需定义 `coord_root → ledger root` 映射、单次操作复用一次 `snapshot()`、并明确为 advisory 预检、权威仍是 ledger 写入时 token 校验 → 见 §3.3。
  - F6（Minor）`role_contract.py` 的 `aep-subagent-fanout-v1` 无 `run_id/provider_session_id/context_lineage` 字段且经 `_neutral` 清洗，manifest 须为独立 schema；`foundation/io.py` 无路径包含校验 helper，需新增 → 见 §4.2/§4.3。
  - F7（Minor）`cli.py:190-197` 固定 `.tmp` 并发竞态、`cli.py:2124-2144` 读 owner 无锁 TOCTOU → 并入 §3.1 收口清单（统一走 `foundation/io.write_json_atomic` + 统一状态锁）。

### 0.6 第二轮复核记录（QoderCLI，2026-12-21T03:49Z，报告 `QODER_INDEPENDENT_REVIEW_v3.md`）

- Verdict：`REVISE_REQUIRED`；F1、F3、F4、F5、F6、F7 **CLOSED**；F2 **PARTIAL**；新增 N1–N5，本 v4 逐条吸收：
  - N1（Major）L2 行「只允许在 L1 内获取」与 `liveness_sentinel.py:645-653,772-797` 顶层公开入口（`release_claim`/`failover`）矛盾 → §3.2 L2 行改为「允许顶层获取，也允许在 L1 内获取；持 L2 禁止获取 L0/L1/L3」。
  - N2（Major）全树 `workspace_lock(` 26 处获取点/15 文件，仅登记 4 处，22 处/12 文件未登记 → §3.2 新增「域外独立叶子锁」行逐一登记，断言仅覆盖登记锁，新增调用点须先登记。
  - N3（Major）`context_lineage` 子序列包含会误杀同父兄弟（lineage 相同 → 恒判 `INDEPENDENCE_VIOLATION`）→ §4.3 改为「禁止链式派生：任一方 lineage 含另一方 run_id 才违规；同父兄弟 lineage 相同允许」。
  - N4（Minor）「前缀/子序列」名称混用、「或 session 指纹」分支未定义 → §4.3 删除前缀概念、给出 `session_fingerprint = sha256(provider_id + "\0" + provider_session_id)` 确定性派生与「均不可得 → UNKNOWN 失败关闭」规则。
  - N5（Minor）L3 顺序「固定 L1→L2→L3」歧义 → §3.2 改为「按需获取；若同时获取 L2 必须早于 L3；允许 L1→L3；拒绝 L1→L3→L2」并补允许/拒绝用例。
  - F3 提醒：`_event_verified` 在 `process()`（664）与 `evaluate()`（359,373）两处被消费，第 3 层直接改 `_event_verified` 本体（已写入 §5.2）。

### 0.7 第三轮复核记录（QoderCLI，2026-12-21T03:55Z，报告 `QODER_INDEPENDENT_REVIEW_v4.md`）

- Verdict：**`APPROVE`**；N1–N5 全 CLOSED；无新 Blocker/Major。编辑性注记（6 条：`_event_verified` 调用点 665→664、`session_fingerprint.py` 复用引语更正、§11 陈旧文字、§12 措辞统一、域外互持为文档级规则、真子序列措辞）已在本 v4.1 应用。

## 1. 仓库现状核对（基于 clean_67dd117 静态核对）

> 行号已按 QoderCLI 盲审实测重钉；括号内为符号名，实现以符号名为准。

| 检查项 | 目标文件 / 测试 | 核对结果 |
|---|---|---|
| 版本与状态 | `pyproject.toml:7`、`CHANGELOG.md:3,9` | 版本 `0.7.25`；CHANGELOG 行 9 声明 v0.7.25 `3,476 passed / 12 skipped / 1` 既存失败 `tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`；本机基线实测见 §8.2 |
| 结果判定与挑战派生 | `evolution_loop.py:172-206`（`record_agent_result`）、`:228-239`（`_event_outcome`）、`:242-246`（`_event_verified`）、`:612-615,696-700`（`processed_events`）、`:693`（`workspace_lock(_lock_path(base), timeout=30.0)`）；journal 追加 `:204-206` → `conversation_journal.py:27-55`（无锁，唯一 `open("x")` tmp + fsync + replace） | `_event_verified` 即 `if hook.get("evidence") or hook.get("verification"): return "verified"`；`record_agent_result` 接受调用方 `verified: bool = True`；`process()` 在 `evolution/.lock` 内做幂等/投影；`release_claim` 调用点约 `:473`，其内部再取 liveness 锁 |
| Sub-Agent fan-out 契约 | `role_contract.py:265`（`SCHEMA_FANOUT="aep-subagent-fanout-v1"`）、`:270-274`（`FANOUT_ROLES`）、`:278-282`（`FANOUT_MIN_PROOF`）、`:285-368`（`subagent_fanout_spec`）、`:371-448`（`handoff_brief`）；`tests/test_subagent_fanout.py`（存在，238 行 / 10,639 B） | 契约只规范化角色与最小 proof/required，全部字符串经 `_neutral` 清洗，**无 `run_id/provider_session_id/context_lineage` 字段**；无提交前硬门禁 |
| 跨进程锁与原子写 | `federation/locking.py:84-180`（`workspace_lock` 类；`DEFAULT_TIMEOUT=10.0` 行 33、`POLL_SECONDS=0.02` 行 34、`__exit__` 160-180）；`foundation/io.py:30-68`（`write_json_atomic`）、`write_text_atomic`；无路径包含校验 helper | Windows `msvcrt.locking`、POSIX `flock`、进程内可重入、20ms 轮询、PermissionError 重试；`write_json_atomic`：同目录唯一 `.tmp`、UTF-8、flush/fsync、`os.replace`、`StorageError` |
| 锁嵌套与无锁写入点 | `evolution_loop.py:693` → `release_claim` → `liveness_sentinel.py:645-652,797`（`_lock_path` 二次 `workspace_lock`）；`claim_conflicts.py:348-350`（真实 `claims/.lock`，timeout 30s）；无锁：`cli.py:190-197`（`atomic_write` 固定 `.tmp`）、`cli.py:200-201`（`atomic_write_json`）、`cli.py:2118-2145`（`coord_task_state`，读 owner 2124-2128 无锁、写 task_states 2144）、`conversation_journal.py:27-55`、`wake_daemon.py:586-587`（`save_state`）、`coord_supervisor.py:484-486`（`_save_state`） | 既有 `workspace_lock` 嵌套：`evolution/.lock → liveness 锁`；`claims/.lock` 为独立锁 |
| 超时与进程管理 | `coord_supervisor.py:14-25`（docstring：`CREATE_NEW_PROCESS_GROUP` 行 22、`taskkill /PID <pid> /T /F` 行 24）、`:395-418`（`_force_kill`：Windows `taskkill /PID /T /F` 398-407、POSIX `killpg SIGKILL` 408-413）、`:627-645`（`_stop_child` terminate→grace→force）；`wake_daemon.py:140-145`（`write_json`）、`:148-155`（`claim_deadline` 默认 600s、clamp 30..86400）、`:290-292,727-731`（adapter 子进程 `timeout=60`） | 三类超时中仅两类有既有常量（60s 投递、600s claim deadline）；`ARTIFACT_RECONCILIATION_TIMEOUT` **无既有计时器**（TASK-004 新增） |
| runtime fencing | `runtime/ledger.py:607-652`（`attempt.started` 投影含 `fencing_token/fenced/session_id`、`task_max_token`）、`:654-684`（`attempt.ended`）、`:741-779`（`evidence.recorded`）、`:1289-1415`（`_check_invariants`）、`:1417-1425`（`_ensure_not_fenced`）、`:1427-1478`（`append`）、`:1482-1529`（只读 API：`get_by_idem_key` 1482-1499、`events` 1501-1504、`snapshot` 1506-1511、`diagnostics` 1513-1514、`replay_from_log` 1516-1520）；`runtime/do_runner.py:13,689-734` | ledger 写入时强制 token 校验并拒绝旧写入；coordination 状态未覆盖；`wake_event_fence.py` 只防 wake router 重复投递 |
| CI | `.github/workflows/test.yml:11-54`（`offline-desktop-sdk` job）、`:55-75`（`test` matrix job，matrix 58-60）、`:76-85`（Windows 3.12 portable 步） | Ubuntu/Windows × Python 3.10/3.12 四组合 + 独立 Windows 3.13 离线桌面 SDK job；本轮未实测 |

### 四个审计问题的实证答案

1. **`verified` 由调用方声明 + 粗判**：`record_agent_result()` 接受调用方 `verified=True/False`，`_event_verified()` 见 truthy `evidence`/`verification` 即判 verified，不校验存在性、哈希或可复现性 → 当前不是强证据 verified。
2. **`subagent_fanout.required=true` 无提交前硬门禁**：契约只规范 brief，缺 evidence 不会被拒绝提交。
3. **锁非全路径统一**：见上表「锁嵌套与无锁写入点」。
4. **旧执行者可能覆盖新执行者**：fencing 只存在于 runtime ledger/attempt 层，不约束 coordination 状态、task_states、evolution state、回执归档。

## 2. 状态域、失败语义与兼容策略

### 2.1 三个不可混淆的状态域

- **Execution**：`RUNNING`、`FAILED`、`TIMEOUT`。
- **Verification**：`PENDING`、`VERIFIED`、`REFUTED`。没有 VALID 证据不得从执行成功推导 VERIFIED。
- **Evolution**：`CHALLENGE_PENDING`、`CONVERGING`、`CONVERGED_DONE`、`HOLD`。

持久化事件须带稳定的 task/run/round/attempt 标识与时间戳；状态迁移可由事件历史重放；人工 override 记录 `actor/reason/rule/before/after/continue_auto_evolution`，不得覆盖或删除原始证据。

### 2.2 Evidence 校验失败语义（固定枚举，`reason_code`）

| 取值 | 含义 | 门禁动作 |
|---|---|---|
| `VALID` | 所有 required role 的 manifest 可解析、文件可读、SHA-256/字节数一致、run 绑定本次 task、三角色物理分离通过 | 允许进入 VERIFIED |
| `MISSING` | required role 无 run / 无 manifest / manifest 列出的文件不存在 | 失败关闭 → `MISSING_SUBAGENT_EVIDENCE` |
| `INVALID` | manifest 不可解析、路径越界（`..`/绝对路径/链接逃逸）、哈希或字节数不符、`run_id` 复用或重复提交、`exit_code` 与声明冲突 | 失败关闭 → `SUPERVISOR_REVIEW`（不得自动 VERIFIED） |
| `INDEPENDENCE_VIOLATION` | 同一 `run_id` / `provider_session_id` / `context_lineage` 兼任多角色，或同角色自签 | 阻止自动 VERIFIED → `SUPERVISOR_REVIEW` |
| `UNKNOWN` | 旧协议/旧 adapter 缺字段，无法判定 | **永不静默视为 VALID**；`required=true` 时失败关闭；仅可显式 `SUPERVISOR_REVIEW` 裁决并留痕 |

每条门禁结论必须记录 `reason_code`、gate 版本、校验时间与证据引用。

### 2.3 向后兼容策略（Opt-in 与 Enforced）

- 配置键 `evolution.subagent_evidence.mode`：`compat`（opt-in，旧任务默认）与 `enforced`（强制）。v0.7.26 发布后新任务默认 `enforced`；`compat` 仅豁免「未声明 `required=true` 的旧任务」。
- 历史事件可读但**不可自动升级**：不回填 `VERIFIED`，不重写旧 manifest。
- 旧 adapter 缺字段 → 记 `UNKNOWN` 并入审计，不猜测补全。
- **compat 模式不得绕过显式 `required=true` 的门禁**；模式切换必须带 `actor/reason` 记审计，禁止静默降级。
- 写入 API 在 `enforced` 下拒绝缺失/过期 `ExecutionFenceContext` 的旧写入路径；`compat` 下仅允许无 fence 的 legacy 写路径并打 `audit_tag: legacy_unfenced`。

## 3. TASK-001A：Shared State & Execution Fence Foundation（底座，最先落地）

> 编号裁定：采用 **TASK-001A**（不占用 TASK-002 Evidence Protocol 既有编号，也不叫 TASK-005A）。

### 3.1 范围（只做最小底座）

1. **统一共享状态写入接口**：在 `coordination/` 内提供单一写入入口（建议 `coordination/state_store.py`，命名/签名由实现时确认），内部复用 `federation/locking.workspace_lock`（`locking.py:84-180`）+ `foundation/io.write_json_atomic`（`io.py:30-68`）；不新建第二套锁或原子写设施。
2. **第一批收口写入点**（当前无锁或实现有缺陷，均须迁到统一接口）：
   - `cli.py:190-197` 的 `atomic_write`（固定 `.tmp` 并发竞态）→ 改用 `foundation/io.write_json_atomic`；
   - `cli.py:2118-2145` `coord_task_state`（读 `claims/<task>/owner.json` 2124-2128 无锁 + 写 `task_states/<task>.json` 2144）→ 读-校验-写在同一状态锁内完成，消除 TOCTOU；
   - `conversation_journal.py:27-55` `append_event` 的共享状态写入路径（journal 追加本身保持 append-only 语义，涉及索引/投影的写走统一接口）；
   - `wake_daemon.py:586-587` `save_state`；
   - `coord_supervisor.py:484-486` `_save_state`；
   - `coordination/task_states/*.json` 全读写。
   - `claims/.lock`（`claim_conflicts.py:348-350`）保留专用锁；`evolution/.lock` 既有实现保留，经统一入口调用。
3. **`ExecutionFenceContext`（只读桥接 runtime ledger token）**：见 §3.3。

### 3.2 锁层级与锁顺序（吸收 F2：允许既有嵌套，禁止新反向嵌套）

既有事实（必须保留、不得破坏）：`evolution_loop.process` 在 `evolution_loop.py:693` 持 `evolution/.lock` 的临界区内调用 `release_claim`（约 `:473`），后者在 `liveness_sentinel.py:645-652,797` 再取一次 `workspace_lock(_lock_path(root))` —— 这是**既有且被允许的嵌套**（`evolution/.lock → liveness 锁`）。

新规则（锁注册表写进 `state_store.py` docstring，并由测试锁定）：

| 层级 | 锁 | 位置 | 允许被谁持有/嵌套 |
|---|---|---|---|
| L0 | `claims/.lock` | `claim_conflicts.py:348-350`，timeout 30s | 叶子锁，**不得**在其临界区内获取其它 `workspace_lock` |
| L1 | `evolution/.lock` | `evolution_loop.py:693` | 事务锁；其内允许按需获取 L2（既有 `release_claim` 嵌套）与 L3 |
| L2 | liveness 锁 | `liveness_sentinel.py:645-653`（锁在 652）、`:772-797`（锁在 797） | **允许顶层获取**（`release_claim`/`failover` 为公开入口），**也允许在 L1 内获取**（既有嵌套）；持 L2 时禁止获取 L0/L1/L3 |
| L3 | state 锁（task_states / wake state / supervisor state / journal 索引） | 新增，统一接口 | **叶子锁**：持 L3 时禁止获取 L0/L1/L2；L1 临界区内如需 L3 按需获取，若同时获取 L2 则 **L2 必须早于 L3**（允许 L1→L3 不经 L2；拒绝 L1→L3→L2） |
| 域外 | 其余 12 个文件中的 22 个 `workspace_lock` 获取点（见下） | `relay/duty.py:180`、`federation/store.py:107`、`federation/engine.py:58,87,347,521,622,692`、`coordination/approvals.py:369,482`、`coordination/client_route_calibration.py:215,303`、`coordination/cockpit_server.py:112`、`coordination/join_reconcile_scan.py:92`、`coordination/join_reconciler.py:113`、`coordination/session_registry.py:55,143`、`coordination/wake_event_fence.py:79`、`coordination/session_lease.py:290`、`coordination/unattended_queue.py:540,558,604` | **独立叶子锁，不在本次 L0–L3 断言范围内**（TASK-001A 不改造它们，也不得在持 L0–L3 任一锁时获取它们，反之亦然——此互持禁令为**文档级规则**，因域外锁不经 `state_store`，thread-local 断言无法强制）；新增 `workspace_lock` 调用点必须先在本表登记 |

（全树 `workspace_lock(` 共 26 个获取点 / 15 个 .py 文件：已登记 4 处 + 域外 22 处；另有 1 处文档示例 `locking.py:87`。）

- 禁止：L3→L1/L2、L2→L1、L0→任何锁、L1→L3→L2、以及域外锁与 L0–L3 互持。实现带线程局部的已持锁层级断言（违规抛 `LockOrderViolation`），断言仅覆盖登记在表中的锁；域外锁视为独立叶子。测试须覆盖：允许用例（L1→L2 既有、L1→L3 不经 L2）、拒绝用例（L1→L3→L2、L3→L1、L0→L1）。
- 锁内只做「读-校验-写」短临界区；`write_json_atomic` 同目录唯一 `.tmp` + `os.replace`；WinError 5/32/33 有界重试与退避，耗尽显式失败；清理异常不覆盖主异常。
- 如果某写入点无法在保持既有调用链的前提下安全获取 L3（例如已被 L1 持有且顺序不明），**不得强行加锁**，须在规格中显式登记为「已知未加锁路径 + 并发边界 + 后续任务」，不得静默放过。

### 3.3 `ExecutionFenceContext`（advisory 预检，权威仍是 ledger 写入校验）

- 字段：`{task_id, attempt_id, fencing_token, run_id}`。
- 只读查询 `runtime/ledger.py` 的只读 API（`snapshot()` 1506-1511、`events()` 1501-1504、`get_by_idem_key()` 1482-1499，均在 `_locked()` 下），读取 projection 的 `task_max_token` 与 attempt 的 `fencing_token/fenced/session_id`（638-652）。**不修改 `runtime/ledger.py`，不造第二套 token**。
- **`coord_root → ledger root` 解析规则必须显式定义并测试**（从与 `coord_root` 同属的 workspace root 推导 `runtime/ledger` 存储位置；解析失败/ledger 不存在 → `FENCE_UNVERIFIABLE`，按 `UNKNOWN` 处理：enforced 下拒绝写入并审计，compat 下打 `legacy_unfenced` 审计标签）。
- 性能与一致性：单次操作只取一次 `snapshot()` 并复用；校验与写入在同一 L3 锁内完成（防 TOCTOU）。
- **定位为 advisory 预检**：只读检查不能替代 ledger 写入时的权威 token 校验（`_ensure_not_fenced` 1417-1425、`append` 1427-1478、`_check_invariants` 1325-1333/1359-1379）。过期 token 在 coordination 侧抛 `STALE_FENCING_TOKEN` / `STALE_EXECUTION_FENCE` 并记审计。必须有测试证明「过期 token 能通过只读桥接预检（若只读），但在 ledger 写入时被拒」以及「coordination 侧预检拒绝旧 token 写入」。

### 3.4 测试

多进程竞争写入（至少 2 进程并发写同一 task_state）、`cli.atomic_write` 迁移后的唯一临时文件、旧 token 写入被拒、锁顺序断言、锁超时、重试退避、legacy 写路径在 enforced 下被拒/在 compat 下留 `audit_tag`。

### 3.5 不做

重构 `runtime/ledger.py`、重写存储层、Job Object 改造、第二套锁、完整超时状态机（属 TASK-004）、改动他人 WIP。

## 4. TASK-002：Sub-Agent Evidence Protocol

### 4.1 `SubAgentRun` 持久记录

复用现有 `subagent_fanout` / handoff 契约，不另造 fan-out 配置体系。字段：`run_id`、`task_id`、`role_id`、`provider_id`、`provider_session_id`、`parent_run_id`、`context_lineage`、`input_manifest`、`output_manifest`、`started_at`、`finished_at`、`exit_code`、`raw_log_ref`、`evidence_sha256`。

`role_id ∈ {implementer, verifier, self_critic}` 表示任务内职责，不授予 Sub-Agent AEP 正式身份：Sub-Agent 不 claim、不签 ACK、不向共享总线提交结果；由正式父 Agent/协调者登记执行、收集制品并负责唯一收敛提交。

### 4.2 磁盘布局与最小 Schema（吸收 F6）

`role_contract.py:265-448` 的 `aep-subagent-fanout-v1` 全部字符串经 `_neutral` 清洗、且无 `run_id/provider_session_id/context_lineage` 字段，因此 manifest 是**独立 artifact 与独立 schema**（`schema_version = "aep-subagent-run-v1"`，与 `aep-subagent-fanout-v1` 并列版本化，**不得塞进 `handoff_brief` 字段**）。

```text
evidence/<TASK_ID>/<RUN_ID>/
  manifest.json     # schema_version = "aep-subagent-run-v1"
  output/           # 制品（不可变，追加修订走新 run_id 或新 manifest 版本）
  raw.log           # 原始执行日志；或 raw_log_ref 指向不可变对象
```

`manifest.json` 最小字段：`schema_version`、`run_id`、`task_id`、`role_id`、`provider_id`、`provider_session_id`、`parent_run_id`、`context_lineage[]`、`input_manifest{ref, sha256}`、`output_manifest[{path, sha256, bytes}]`、`started_at`、`finished_at`、`exit_code`、`raw_log_ref`、`evidence_sha256`。

路径包含校验（`foundation/io.py` 现无此 helper，需新增并在 TASK-002 实现）：`TASK_ID`/`RUN_ID` 先经安全名规则校验；拼路径前规范化，`resolve()` 后必须 `is_relative_to(evidence_root)`；Windows 大小写不敏感比对；拒绝 `..`、绝对路径、符号链接/reparse point 逃逸、保留设备名；读取时重算 manifest 哈希与每个 `output_manifest` 条目的 SHA-256/字节数。

拒绝：路径越界、缺失文件、哈希不符、字节数不符、`run_id` 复用、manifest 不可解析、无法定位的 `raw_log_ref`。日志与制品不可变；修订以新 manifest/事件追加。

### 4.3 三角色物理分离校验（吸收 N3/N4）

`implementer` / `verifier` / `self_critic` 三者必须同时满足：
1. `run_id` 互异；
2. `provider_session_id` 互异——确定性规则：两侧 `provider_session_id` 均非空时直接比较；任一为空时回退比较 `session_fingerprint = sha256(provider_id + "\0" + provider_session_id)`（注意：`coordination/session_fingerprint.py` 的 `compute()` 是对 `("agent","exe","title","session_marker","model_marker")` 规范化 JSON 求 sha256，不是本公式，**不复用**；直接用本公式）；两者均不可得 → `UNKNOWN` → 失败关闭；
3. **禁止链式派生**：任一方 `context_lineage` 中**包含**另一方 `run_id`（即对方是自己的祖先）→ `INDEPENDENCE_VIOLATION`。**同父兄弟的 lineage 相同（如均为 `[parent_run_id]`）是允许的，不构成违规**。

`context_lineage` 定义为「按时间顺序的祖先 `run_id` 列表（不含自身）」；包含判定采用**真子序列**：列表 B 被列表 A 包含 ⇔ B 非空、B 的元素按序全部出现在 A 中、且 `len(B) < len(A)`（「长度 ≥ 1」指被包含列表 B）。不使用「前缀」概念。任一不满足 → `INDEPENDENCE_VIOLATION` → `SUPERVISOR_REVIEW`，禁止自动 VERIFIED。测试用例须含：同父三兄弟（lineage 均为 `[parent]`）→ 通过；链式派生（verifier 的 lineage 含 implementer 的 run_id）→ `INDEPENDENCE_VIOLATION`。`FANOUT_ROLES`（`role_contract.py:270-274`）与 `FANOUT_MIN_PROOF`（278-282）可复用，但分离判据字段只存在于新 manifest。

### 4.4 状态流与硬门禁

```text
PENDING → DISPATCHED → RUNNING → EVIDENCE_SUBMITTED → INDEPENDENCE_CHECK
  ├─ 依赖/同源违规 → INDEPENDENCE_VIOLATION → SUPERVISOR_REVIEW
  └─ 检查通过 → (缺证据) MISSING_SUBAGENT_EVIDENCE
                 (证据完整且 VALID) VERIFIED
```

`required=true` 时，任一必需角色没有可读、可验证且绑定本次 `run_id` 的证据，父任务结果提交必须失败关闭落入 `MISSING_SUBAGENT_EVIDENCE`，不得产生成功形状回退。门禁在正式结果提交入口执行，不是提示词/UI/报告层提醒。

## 5. TASK-003：Claim、Evidence 与 Convergence Gates

### 5.1 Claim Gate

正式结果声明必须与真实退出状态、失败记录和当前 attempt 对齐；成功声明不能仅由调用方布尔值或文本结论决定；`RUNNING`/`TIMEOUT`/`FAILED` 与成功声明冲突时拒绝提交并记录冲突。

### 5.2 Evidence Gate（吸收 F3：权威层在 `evolution/.lock` 事务内 + 入口前置校验 + 消费层按 manifest 重算）

既有事实：`record_agent_result`（`evolution_loop.py:172-206`）仅向 journal 追加事件（`:204-206` → `conversation_journal.py:27-55`，无锁），而幂等/副作用投影 `processed_events`（`:612-615,696-700`）在 `process()` 的 `evolution/.lock`（`:693`）临界区内。因此「在 record_agent_result 处与持久化同锁同原子边界」在现结构下**不成立**，Gate 分三层落地：

1. **权威层（唯一事务边界）**：`process()` 的 `evolution/.lock` 临界区内（`evolution_loop.py:693`）。锁内顺序：读当前 attempt/fence 状态 → 校验 manifest/哈希/路径包含/三角色独立性（`aep-subagent-run-v1`）→ 重算 outcome（不再信任调用方 `verified` 布尔）→ **一次性写入「gate 结论 + reason_code + 证据引用 + processed_events 投影」**，要么全部提交要么全不提交。只有 `VALID` 才允许投影为 VERIFIED 并派生挑战。
2. **入口前置校验（fail-fast，不产生权威结论）**：`record_agent_result` 在追加 journal 之前调用同一个只读校验函数；`enforced` 下若 `verified=True` 却缺 `evidence_ref{run_id, manifest_sha256}` 或校验非 `VALID`，**拒绝追加并返回错误**（不写 journal）；`compat` 下允许追加但强制打 `evidence_status: UNKNOWN/INVALID` 与 `audit_tag`。
3. **消费层防御复核**：`_event_verified()`（`evolution_loop.py:242-246`）**删除**「truthy `evidence`/`verification` 即 verified」的判定，改为只消费权威层 gate 结论；若结论缺失则按 manifest 引用重算，重算失败 → `UNKNOWN`，不得回退到 truthy 判定。注意 `_event_verified` 在 `process()`（`:664`）与 `evaluate()`（`:359,373`）两处被消费，第 3 层必须直接改 `_event_verified` 本体以同时覆盖两处。

compat 语义（明确防绕过）：`compat` 只豁免「未声明 `required=true` 的旧任务」；旧格式事件（无 manifest 引用）映射为 `UNKNOWN` + `audit_tag: legacy_unverified`，**不自动升级为 VERIFIED、不自动派生 CATFISH_CHALLENGE**，仅可显式 `SUPERVISOR_REVIEW` 裁决后派生。`enforced` 下任何调用方传 `verified=True` 而无持久化 manifest 引用（`run_id` + manifest 哈希）一律拒绝。门禁常量无既有落点（`evolution_gate.py` 中无 `enforced/compat/mode/schema` 字样），TASK-003 新建 `coordination/evolution_gate.py` 承载。

### 5.3 Convergence Gate

按任务状态决定是否接受结果；同一结果事件只处理一次（复用 `processed_events`）。`CONVERGED_DONE` 后不再自动派生同一轮挑战；`--force-round` 必须创建全新 round ID，记录发起者与人工授权理由，不得改写旧轮证据。override 审计字段统一 `actor/reason/rule/before/after/continue_auto_evolution`；默认 override 不继续自动进化。

## 6. TASK-004：Timeout Artifact Recovery 与 fencing

```text
RUNNING → TIMEOUT_DETECTED → RECONCILING
  ├─ 制品完整 → TIMEOUT_WITH_ARTIFACTS
  ├─ 无制品   → TIMEOUT_NO_ARTIFACTS
  └─ 执行仍未终止 → WAITING_FOR_TERMINATION → FENCING_REQUIRED
```

- 三类超时按**归属**拆分（吸收 F4）：
  - `DELIVERY_TIMEOUT`：adapter 子进程请求超时 60s（`wake_daemon.py:290-292,727-731`），只代表投递调用结束，不证明子任务结束；
  - `AGENT_EXECUTION_TIMEOUT`：claim deadline 默认 600s、clamp 30..86400（`wake_daemon.py:148-155`）；
  - `ARTIFACT_RECONCILIATION_TIMEOUT`：**新增**，代码中无既有计时器，锚定在 ledger/evidence 层的收割计时，不挂在 adapter 子进程上。
- **超时终止白名单**（吸收 F4，与既有 supervisor 对齐）：
  - **允许**：本次执行自己创建、且由 supervisor 持有进程句柄/进程组的子进程树——宽限期（`_stop_child` terminate→grace，`coord_supervisor.py:627-645`）后强杀整棵进程树/进程组（Windows `taskkill /PID <pid> /T /F`、POSIX `killpg SIGKILL`，`_force_kill` 395-418）**明确列入白名单**，是宽限期后的规定行为，不得被白名单规则禁止。
  - **禁止**：终止非本次执行创建、或未持有句柄的进程；按进程名相似度终止；终止用户桌面软件。桥接唤醒的桌面客户端只释放租约并转交。
  - 每次终止记录 pid、父 pid、命令行、句柄来源、时间、退出码。
  - **超时清理写操作前必须校验 fencing token**（经 §3.3 `ExecutionFenceContext`），防止与已重新 claim 的新 attempt 发生 stale-kill 竞态；仅当原进程已终止或句柄判定不可写时才可提前收割。
- 收割记录：Run ID、文件是否仍在变化、残留进程、工作区 diff、日志与退出状态、SHA-256 manifest、独立复验结果、采集时间。
- fencing：每个 attempt 单调递增 generation/fencing token，经 TASK-001A 的 `ExecutionFenceContext` 校验；旧 token 写入拒绝并审计；不靠「旧进程理论上已退出」作互斥。

## 7. TASK-005：Resilient Store Integration（剩余路径收口）

在 TASK-001A 底座上完成剩余 coordination 状态路径接入：coord supervisor 状态、evolution state、wake 回执/结果归档的其余写入点；不新建锁/原子写设施；**不修改 `runtime/ledger.py`**；WinError 5/32/33 有界重试退避；清理不覆盖主异常；锁重入/超时/跨平台行为以既有实现为准并用故障注入测试验证。

边界：TASK-001A 只做统一写入接口 + task_states/coord-task-state/wake state/结果归档首批锁 + `ExecutionFenceContext`；TASK-005 做剩余路径接入、故障注入矩阵与回归棘轮。

## 8. TASK-006：回归、Provider 契约与发布

### 8.1 最小 Provider 证据契约

结果至少记录 `provider_id`、`provider_session_id`、执行/请求 ID（如提供）、开始/结束时间、退出状态、错误类别、原始日志或可审计引用及摘要哈希。失败分类固定为 `RATE_LIMITED`、`QUOTA_EXHAUSTED`、`CAPACITY_EXHAUSTED`、`AUTH_FAILED`、`OFFLINE`、`UNKNOWN`；保留 provider 原始错误引用，禁止静默成功回退；不重写适配器体系。

### 8.2 基线记录格式与实测

归档目录 `v0.7.26/baseline/`：`commit.txt`、`source-tree-67dd117.txt`、`source-worktree-status.txt`、`snapshot-integrity.json`、`environment.txt`、`pytest-command.txt`、`pytest-full.log`、`pytest-summary.json`、`baseline-report.md`。

必填字段：`commit_sha`、`python_executable`、`command`、`total`、`passed`、`failed`、`errors`、`skipped`、失败用例完整 traceback、与 CHANGELOG `3,476 / 12 / 1` 的对照结论。基线在 `clean_67dd117` 上运行（§0.2），与源仓库工作树隔离。

**实测结果（2026-12-21T03:42Z，`baseline/pytest-summary.json` / `baseline-report.md`）**：`2 failed, 3453 passed, 16 skipped, 1123 subtests passed`（652.36s，exit 1）。失败 2 条：① `tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway` = CHANGELOG 声明的既存环境失败；② `tests/test_workspace_portability.py::TestGitTracking::test_workspace_example_json_is_tracked` = 基线树无 `.git` 的环境产物（源仓库中该文件确为 tracked）。与 CHANGELOG `3,476 / 12 / 1` 差异：passed -23、skipped +4、failed +1（即 ②），如实记录未调数字。

### 8.3 验收矩阵

| 类别 | 通过条件 | 阶段 |
|---|---|---|
| 单测 | 三态域、失败语义枚举、状态迁移、Claim/Evidence/Convergence Gate、幂等、manifest 校验 | TASK-001A/002/003 |
| Windows 实机 | 文件锁冲突、原子替换、WinError 5/32/33 重试、清理异常、多进程竞争、旧 token 拒绝 | TASK-001A/005/006 |
| Provider 契约 | 最小证据字段与六类失败分类可复验；不重写 adapter | TASK-006 |
| 真实 Sub-Agent 裂变 | QoderCLI + Copilot CLI 真实运行，独立性检查与证据回收通过 | TASK-002/006 |
| 故障注入 | 超时、旧 attempt 写入、进程残留、缺失/损坏制品、锁超时、重复事件拒绝 | TASK-003/004/005 |
| 既存失败基线 | 对照 v0.7.25 基线单独报告，既存失败不计新增回归 | TASK-006 |
| CI | 以 `.github/workflows/` 实际矩阵与运行结果为准 | TASK-006 |

## 9. 分任务实施顺序与门禁

1. 本规格书修订 → 2. QoderCLI 盲审（只给 `clean_67dd117` 路径 + 本文件 + 审计任务；争议时第二轮交叉核对）→ 3. 基线冻结（§8.2）→ 4. **TASK-001A** → 5. **TASK-002** → 6. **TASK-003** → 7. **TASK-004** → 8. **TASK-005** → 9. **TASK-006** 发版（版本三处 + CHANGELOG + tag/push/Release 对账）→ 10. Arena 实机回归。

每任务独立 commit 并推送；v0.7.26 统一 tag/Release。任务编号：`TASK-001A` 底座 → `TASK-002` Sub-Agent Evidence Protocol → `TASK-003` Claim/Evidence/Convergence Gate → `TASK-004` Timeout Artifact Recovery → `TASK-005` Resilient Store Integration → `TASK-006` Full Regression & Release。

## 10. 不做什么

- 不建设 Computer Use Gateway；不做可信度评分系统；不增加 Cockpit 新模块；不做 40 ops/s 吞吐优化。
- 不实现 PrintWindow 完整后台捕获；不以 Job Object 全面替代 `taskkill`。
- 保留现有 UIA/OCR 与桌面投递能力；不重写适配器体系，不做七家适配。

## 11. 未确认项

- QoderCLI 复核已完成三轮：第一轮盲审 `REVISE_REQUIRED`（F1–F7，见 §0.5）→ 第二轮 `REVISE_REQUIRED`（F1/F3–F7 CLOSED，F2 PARTIAL + N1–N5，见 §0.6）→ 第三轮对 v4 定向确认 **`APPROVE`**（N1–N5 全 CLOSED，无新 Blocker/Major，`QODER_INDEPENDENT_REVIEW_v4.md`）。规格书已可冻结落盘源仓库 `docs/coordination/V0_7_26_SPEC.zh-CN.md`。
- 基线实测结果以 `baseline/` 归档为准；与 CHANGELOG `3,476 / 12 / 1` 的差异须如实记录，不得调数字。
- CI 实际运行结果未实测。
- `state_store.py` 命名/签名、锁层级常量名、`coordination/evolution_gate.py` 新模块布局、`coord_root → ledger root` 解析函数名，属实现期决定，需在 TASK-001A/003 首个 commit 中固定并补测试。
- 任务编号 `TASK-001A/002/003/004/005/006` 为 v0.7.26 新增命名空间（clean_67dd117 全树 grep `TASK-00` 无匹配，无冲突）。

## 12. 与裁定的差异与建议

1. **Evidence Gate 应挂在共享结果事务入口**：`evolution_loop._event_verified()` 只查字段，权威 Evidence Gate 落在 `process()` 的 `evolution/.lock` 临界区（`evolution_loop.py:693`）事务内，`record_agent_result` 仅做入口 fail-fast 前置校验（§5.2）。
2. **复用既有 fanout 契约**：`role_contract.subagent_fanout_spec()` 已规范角色与 min_proof，TASK-002 增加 `SubAgentRun`/manifest 层，不替换既有字段。
3. **锁复用既有实现、不造第二套**：TASK-001A/005 迁移/加锁 supervisor、evolution、task_states、wake state、回执归档等真实写入路径，并声明锁粒度与锁顺序。
4. **runtime ledger 已有更强 fencing，桥接而非重写**：只读 `ExecutionFenceContext` 桥接，不修改 `runtime/ledger.py`。
5. **三类超时在现有生命周期上补状态机**：60s adapter 子进程与 600s claim deadline 不合并；TASK-004 在 delivery receipt 与 supervisor 生命周期上补充三态超时收割，不替换 desktop bridge/UIA/OCR。
6. **最大风险**：把「evidence 字段存在」当证据完整、把锁覆盖当全任务 fencing。优先级：真实 Evidence Gate + attempt fencing + task-state 写入锁，三者缺一仍可能自证成功或旧执行者覆盖。
