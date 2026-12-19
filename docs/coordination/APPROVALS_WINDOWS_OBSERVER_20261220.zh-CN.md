# 受管审批消费闭环与 Windows UIA/OCR 物理观测接线（v0.7.22）

> 目标：消除 v0.7.21 声明的已知边界，让 Windows 无人值守运行打通最后一公里。
> 边界：新增能力集中在 `coordination/` 独立模块、`policy_executor` / `wake_daemon` / `shared_feed` 联动与 `tests/`；未触碰他人 WIP（`adapters/*`、`tests/test_cli_adapters.py`、`gemini.py`、根 `runtime/`）。

## 0. 结论先行

| 任务 | 交付 | 验证 |
|---|---|---|
| 1. 审批消费与恢复闭环 | 新增 `coordination/approvals.py`（`aep-approvals-v1`）；CLI `aep coord-approvals list|approve|reject`；`approve` 解除 `task_states/<T>.json` 阻断并在 `shared_feed` 发公告；`reject` 保持阻断；`policy_executor(approval_root=, approval_id=)` 一次性消费凭证 | `tests/test_approvals.py` 13 条 |
| 2. Windows 真实观测接线 | 新增 `coordination/windows_observer.py`（`aep-windows-observer-v1`）三层管线：可选 `uiautomation` → 可选 `rapidocr_onnxruntime` 局部 OCR → 标准库标题+剪贴板；OCR 限流词反哺 `liveness_sentinel.record_quota`；`wake_daemon` 解析 `before_probe/after_probe/marker` 结构化回执并经 `physical_delivery` 判定 `DELIVERY_VERIFIED` | `tests/test_windows_observer.py` 11 条、`tests/test_wake_evidence.py` 6 条 |
| 3. 角色脚手架 + 文档棘轮 | 新增 `coordination/roles_scaffold.py`（`aep-roles-v1`，commander/executor/catfish 候选池）；`workspace-init --roles-scaffold`、`coord-migrate --apply --roles-scaffold` 写 `shared/roles.json`（已存在不覆盖）；`liveness_sentinel` 读候选池自动识别指挥官顺位；manifest **135 命令 / 76 有说明 / 59 未记录**（棘轮 62 → 59） | `tests/test_roles_scaffold.py` 6 条、`tests/test_skill_manifest.py` |

## 1. 审批消费与恢复闭环（`coordination/approvals.py`）

### 1.1 存储与不可覆盖铁律

目录（全部在 `<coord_root>/approvals/` 下）：

- `<id>.json` — 请求原件（`aep-approval-request-v1`，由 `policy_executor.suspend_confirmation` 写入）。**永不改写**。
- `decided/<id>.json` — 决断记录（`aep-approval-decision-v1`），`open("x")` + `fsync` 一次性写入；已存在即抛 `ALREADY_DECIDED:<id>`。
- `consumed/<id>.json` — 一次性凭证消费记录（`aep-approval-consumption-v1`），同样 `open("x")` 一次性写入；已存在即抛 `APPROVAL_ALREADY_CONSUMED:<id>`。
- `audit.jsonl` — 追加式哈希链（`prev_sha256` + `event_sha256`，`open("a")` + `fsync`），记录 `APPROVED` / `REJECTED` / `CONSUMED`。
- `.lock` — `workspace_lock` 跨进程/跨线程锁，所有写操作在锁内完成。

### 1.2 CLI

```text
aep --coord-root <ROOT> coord-approvals list [--json] [--all]
aep --coord-root <ROOT> coord-approvals approve --id <ID> --actor <human|commander> [--note <理由>]
aep --coord-root <ROOT> coord-approvals reject  --id <ID> --actor <human|commander> [--note <理由>]
```

- `list` 只读，默认仅列 `AWAITING_HUMAN`；每行含 `id`、`task_id`、`rule`、`reason`、`question`、`allow_label`、`created_at`、`step_index`、`operation`；`--all` 同时列已决/已消费。
- `approve`：
  1. 写一次性 `decided/<id>.json`（`decision=APPROVED`、`actor`、`note`、`at`）；
  2. 合并更新 `task_states/<T>.json`：`phase` 恢复为 `in_progress`（有 owner/claim）或 `ready`（无 owner），`human_required=false`，移除 `blocked_reason`，写入 `approval_id`/`approval_status`/`approved_at`/`approved_by`；
  3. 向 `shared_feed` 追加一条 `kind=message` 公告（`actor=system`，`raw_hook.origin=approvals`，含 `approval_id`/`task`/`owner`），`coord-watch` 作为未读 `announcement` 捕获并可唤醒执行者；
  4. 追加审计链事件。
- `reject`：同样写一次性决断与审计；`task_states/<T>.json` 保持 `phase=blocked`，`blocked_reason=APPROVAL_REJECTED[:note]`，`human_required=false`；公告文本明确「任务保持阻断，严禁继续该动作」。被拒绝的请求不能被消费（`NOT_APPROVED`）。

### 1.3 一次性凭证与防重放

`policy_executor.PolicyExecutor(..., approval_root=<coord_root>, approval_id=<ID>)` 在安全门返回 `confirm` 时：

1. 调用 `approvals.consume_token(root, approval_id, task=task, step_index=step.index, operation=operation, rule=decision["rule"])`；
2. 校验：请求存在、决断为 `APPROVED`、未被消费、任务/步骤/操作/规则全部匹配（否则 `APPROVAL_SCOPE_MISMATCH:*`）；
3. 成功后写 `consumed/<id>.json` 并追加 `CONSUMED` 审计，本步骤放行执行，`step.note` 记录 `approved once`，结果带 `approval_consumed`；
4. 同一 `approval_id` 再次使用 → `APPROVAL_ALREADY_CONSUMED:<id>`，回落到正常 `NEEDS_CONFIRMATION` 停止，`confirmation.approval_error` 记录原因；
5. 凭证只放行「该任务、该步骤、该操作、该规则」这一次，**绝不永久豁免同类规则**。

## 2. Windows 观测与结构化唤醒证据

### 2.1 `coordination/windows_observer.py`（`aep-windows-observer-v1`）

`observe(*, hwnd=None, uia=None, ocr=None, capture=None, base_probe=None, include_ocr=True)` 返回与 `physical_delivery` 兼容的快照（`window_present`/`target_hwnd`/`foreground_hwnd`/`window_title`/`composer_text`/`conversation_text`/`clipboard_text`）加观测元数据：`layers`、`uia_used`、`ocr_used`、`ocr_text`、`ocr_lines`、`quota_detected`、`quota_phrase`。

分层规则：

| 层 | 触发 | 行为 |
|---|---|---|
| Layer 3 标准库兜底 | 始终 | `physical_delivery.windows_probe()`：前台窗口标题 + 只读剪贴板；`layers` 总含 `stdlib` |
| Layer 1 可选 `uiautomation` | 已安装或注入 `uia=` | 从窗口句柄读焦点输入框 `ValuePattern`/`Name` 作 `composer_text`，消息节点文本作 `conversation_text`；两者齐备时不再跑 OCR |
| Layer 2 可选 `rapidocr_onnxruntime` + 截图 | UIA 为空且装了 OCR 或注入 `ocr=`/`capture=` | 对窗口底部输入区/会话区局部 OCR：输入框 OCR 为空记为 `composer_text=""`（可用于 `composer_changed`），识别 `Rate limit` / `Usage limit` / `额度` / `配额` 等限流词 |

- 非 Windows 或任一可选组件缺失/抛错：对应字段为 `None`，不猜 `True`，纯标准库环境零报错。
- `make_probe(**kwargs)` 返回零参探针，可直接传给 `physical_delivery.deliver(probe=...)` 或 `PolicyExecutor(probe=...)`。
- `apply_quota_signal(root, agent, observation)`：当 `quota_detected` 为真时调用 `liveness_sentinel.record_quota(reason="usage_limit", source="ocr")` 写入 `liveness/quota/<agent>.json`，随后 `coord-liveness` / `coord-watch` 的探活报告 `QUOTA_EXHAUSTED`；未检测到限流词时不写任何文件。
- `physical_delivery.build_receipt` 可直接使用 observer 快照：OCR 在会话区看到唯一 marker 且窗口/前台校验通过 → `DELIVERY_VERIFIED`；只在输入框 → `content_in_composer_not_sent`。

### 2.2 结构化 Wake Evidence 桥接（`wake_daemon.py`）

- `structured_wake_evidence(stdout)`：从唤醒脚本/受管执行器输出中提取含 `before_probe`、`after_probe`、`marker`（可选 `action`/`dispatched`/`error`/`expected_hwnd`）的 JSON 对象。
- `_adapter_transport.send` 解析到该回执后直接调用 `physical_delivery.build_receipt(...)`：
  - `DELIVERY_VERIFIED` → 返回 `status=DELIVERED` + `event_id_visible=True` + `visible_event_id` / `visible_session_id`（取自路由已解析会话），`wake_router` 记为 `DELIVERED`，`coord-watch` 记成功并进入冷却，**不会误触发 3 次退避熔断**；
  - `DISPATCHED` → 返回 `INPUT_SUBMITTED`（`input_submitted=True`），仍按失败计入退避（只认证据）；
  - `FAILED` → 返回 `FAILED`。
- 没有结构化回执时保持既有 `adapter_report(stdout)` 行为不变。

## 3. `shared/roles.json` 脚手架与指挥官顺位

- `coordination/roles_scaffold.py`（`aep-roles-v1`）：`build_scaffold(agents=, commander=)` 生成 `roles` / `pools.commander|executor|catfish` / `agents`；`ensure_scaffold(...)` 只在文件不存在时写入（已存在不覆盖，返回 `created: false`）。
- 入口：
  - `aep workspace-init --workspace W --roles-scaffold [--commander qoder]` → 写 `<coord>/shared/roles.json`，配置写入 `roles_file` / `roles_created`；
  - `aep coord-migrate --apply --roles-scaffold [--commander qoder]` → 迁移时额外写 `shared/roles.json`（`writes_performed` 2 → 3，仅当文件确实新建）；默认 commander 为 `--source`。
- `liveness_sentinel.commander_pool(root)`：依次读取 `pools.commander` 与 `roles`/`agents` 中声明为 `commander` 的 agent；`is_commander` 即基于该函数。
- `failover`：`commander` 为真时（roles 文件自动识别或 `--role commander`），候选者排序优先取指挥官池中的下一顺位，再按（活跃 claim 数, agent 名）排序；交接简报角色为 `commander`。`coord-failover` 不再需要每次手动传 `--role`。

## 4. 文档棘轮

- 新增 `coord-approvals` 命令并带完整 `help`/`description`。
- 补齐 3 条高频既有命令的说明：`coord-claim`、`coord-release`、`coord-task-state`。
- 重生成 `docs/coordination/SKILL.md` 与 `skill-manifest.json`：**135 命令 / 76 有说明 / 59 未记录**；`tests/test_skill_manifest.py::UNDOCUMENTED_CEILING` 62 → 59；`THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md` 计数同步 135/76/59。

## 5. 已知边界（如实声明）

- 审批决断由 `--actor` 声明，不是身份认证；任何能写协作区的人都能调用 `coord-approvals`。它记录「谁声明批准」而不是证明「谁真的有权限」。
- `approve` 只解除对应请求的 `blocked` 状态并发布公告；执行者仍需自己在 `PolicyExecutor` 中携带 `approval_root`/`approval_id` 才能消费凭证，其他工具/旧代码路径不会自动读取审批。
- OCR 在无 `rapidocr_onnxruntime` 或无法截图的平台不运行；`composer_text=""` 表示「OCR 在输入框区域没识别到文本」，不是对输入框状态的绝对证明。
- UIA 读取依赖窗口暴露无障碍树；Electron/WebView2 未开启无障碍时 UIA 为空，需 OCR 或外部驱动把 `composer_text`/`conversation_text` 并入观测。
- 结构化回执的 `DELIVERED` 仍要求 marker ≥4 字符、会话文本可见且目标窗口/前台校验不为 `False`；缺任一项只算 `DISPATCHED`/`INPUT_SUBMITTED`，不会升级为成功。
- `roles.json` 的候选池是静态声明，不表示在线；真实可用性仍由 `coord-liveness` 的进程/心跳/额度信号判定。
