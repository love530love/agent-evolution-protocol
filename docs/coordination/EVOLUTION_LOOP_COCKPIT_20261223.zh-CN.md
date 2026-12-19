# 自主进化闭环、审批自动续跑与本地控制塔（v0.7.23）

本文件记录 v0.7.23 的设计、不变量与运维入口。对应变更：

- `coordination/approvals.py`（审批通过公告附带 `resume_hint`）
- `coordination/shared_feed.py`（透传 `raw_hook` / `resume_hint`）
- `coordination/role_contract.py`（`handoff_brief` 支持 `approval_id` / `negative_constraints`）
- `coordination/wake_daemon.py`（审批凭证注入、`resume_hint_for`、`handoff_for_resume`、全局熔断）
- `coordination/evolution_loop.py`（红皇后—鲶鱼—创造性破坏，默认只读）
- `coordination/cockpit_server.py`（零依赖本地控制塔，仅监听 `127.0.0.1`）
- `coordination/windows_probe_doctor.py`（`aep doctor --windows-probe` 只读诊断）
- `cli.py`（`coord-evolution-loop`、`coord-cockpit`、`doctor --windows-probe`）

Windows 11 实机部署步骤见同目录《Windows 11 多厂商 Agent 无人值守实战配置指南》
（`WINDOWS_UNATTENDED_GUIDE_20261223.zh-CN.md`）。

---

## 1. 审批通过自动续跑上下文（Approval Auto-Resume Context）

### 1.1 数据流

```
policy_executor(managed=True) 触发 NEEDS_CONFIRMATION
  ├─ approvals/<id>.json                     （请求记录，不可改写）
  ├─ task_states/<T>.json                    （phase=blocked, human_required=true）
  └─ shared_feed 公告                         （阻断通知）
        │
        ▼  人类/指挥官执行
   aep coord-approvals approve --id <id> --actor human
   或 coord-cockpit 网页点击 Approve
        ├─ approvals/decided/<id>.json      （open("x") 一次性写）
        ├─ approvals/audit.jsonl            （哈希链 prev_sha256 / event_sha256）
        ├─ task_states/<T>.json             （解除 blocked → ready/in_progress）
        └─ shared_feed 公告                 （raw_hook.resume_hint = {approval_id, task_id, target_agent}）
        │
        ▼
   wake_daemon.high_priority_events          （透传 resume_hint）
   wake_daemon.resume_hint_for               （校验 APPROVED + 未消费 + 目标匹配）
   wake_daemon.handoff_for_resume            （role_contract.handoff_brief(approval_id=...)）
   wake_daemon.wake_text                     （追加 [resume approval_id=... task=...]）
        │
        ▼
   PolicyExecutor(approval_root=coord_root, approval_id=brief["approval_id"])
        └─ approvals.consume_token(...)     （一次性消费：task/step/operation/rule 全匹配）
              └─ approvals/consumed/<id>.json（open("x")；重放抛 APPROVAL_ALREADY_CONSUMED）
```

### 1.2 不变量

1. **请求记录不可改写**：`approvals/<id>.json` 永远只读；决断与消费分别写
   `approvals/decided/<id>.json`、`approvals/consumed/<id>.json`，均用 `open("x")`。
2. **审批是一次性凭证，不是永久豁免**：`consume_token` 仍校验 task/step/operation/rule，
   消费后 `resume_hint_for` 返回 `None`，已花费的 token 不会再被注入 brief。
3. **公告只在通过时携带 `resume_hint`**：拒绝的公告 `raw_hook.resume_hint` 为 `null`，
   `shared_feed` 不会给事件挂上 `resume_hint` 字段。
4. **目标校验**：`resume_hint.target_agent` 非空且与当前 agent 不一致时，不注入；
   无 owner 的任务 `target_agent` 为空字符串，允许任意被唤醒者领取。
5. **brief 安全过滤**：`role_contract.handoff_brief` 对 `approval_id` 要求
   `[A-Za-z0-9][A-Za-z0-9_.-]{3,127}`；`negative_constraints` 经 `_neutral` 校验，
   含路径或 shell 命令标记的条目会被拒绝（进化循环在生成 brief 前已先过滤）。

### 1.3 入口

```bash
aep --coord-root <COORD> coord-approvals list --json
aep --coord-root <COORD> coord-approvals approve --id <ID> --actor human --note "ok"
aep --coord-root <COORD> coord-approvals reject  --id <ID> --actor human --note "unsafe"
```

网页入口见第 3 节（底层调用同一套 `approvals.approve/reject`）。

---

## 2. 红皇后—鲶鱼—创造性破坏引擎（`evolution_loop.py`）

### 2.1 事件源

`record_agent_result(root, task_id=, agent=, verified=, outcome=, evidence=,
summary=, reason=, constraints=, now=)` 向共享日志追加一条
`kind="result"` 事件，`raw_hook` 固定包含：

```json
{
  "origin": "evolution-loop",
  "kind": "agent_result",
  "task": "T7",
  "agent": "qoder",
  "verified": true,
  "outcome": "verified",
  "evidence": ["pytest -q: 12 passed"],
  "reason": "",
  "negative_constraints": [],
  "at": "..."
}
```

`shared_feed` 将其归类为 `agent_result`。`verified=True` 且 `outcome` 不在失败集合
（`failed/failure/rejected/refuted/beaten/error`）中才算「带验证证据的结果」；
`verified=False` 或失败 `outcome` 计入连续失败。

### 2.2 鲶鱼挑战（`CATFISH_CHALLENGE`）

- 从 `shared/roles.json` 的 `pools.catfish` 选择目标，**排除来源 agent 自己**；
  候选池为空或只剩来源时动作状态为 `NO_CATFISH_CANDIDATE`，不写任何文件。
- `apply=True` 时调用 `legion_ledger.challenge(...)` 写入
  `legion/challenges/<challenge_id>.json`（`kind="catfish_challenge"`，
  带 `evidence`、`cheapest_test`、`stop_condition`），并在 `shared_feed` 发布
  `[CATFISH_CHALLENGE] ...` 公告（`raw_hook.type=CATFISH_CHALLENGE`）。
- `coord-watch` 的 `high_priority_events` 会读到定向给该鲶鱼的 challenge 文件并唤醒它。
- 一次已验证结果会把该任务的连续失败计数清零。

### 2.3 创造性破坏（`CREATIVE_DESTRUCTION`）

同一任务连续失败达到阈值（默认 3，`--threshold`）且 `apply=True` 时：

1. **归档污染分支快照**：`evolution/archive/<task>/<destruction_id>.json`
   （`open("x")` 写一次；含当时的 `task_state`、`claim`、全部失败记录与提炼后的约束）。
2. **释放原执行者租约**：`liveness_sentinel.release_claim(root, task, failed_agent)`
   （owner-checked；若租约属于别人则 `released: false, reason: owner_mismatch`，不误删）。
3. **重置任务状态**：`task_states/<task>.json` 变为 `phase="ready"`、`owner=""`、
   `blocked_reason="CREATIVE_DESTRUCTION:<id>"`，写入 `negative_constraints`、
   `destruction_id` 与 `next_action`。
4. **调度新候选者**：从 `pools.executor` 选择，排除失败者；优先当前 `ONLINE_IDLE`
   且未被 blocked 的候选，否则取池中第一个。生成 `handoff_brief`（角色
   `successor`，携带精简后的 `negative_constraints`）与 `next_commands`
   （`aep --coord-root <root> coord-claim --agent <candidate> --task <task>`）。
5. **写破坏记录**：`evolution/destructions/<destruction_id>.json`（`open("x")`），
   含 `released_claim`、`handoff`、`archive_ref`、`negative_constraints`。
6. **公告**：`shared_feed` 发布 `[CREATIVE_DESTRUCTION] ...`（`raw_hook.target` 为新候选者）。

`Negative Constraints` 由失败原因与 `negative_constraints` 清洗去重而来（去掉路径分隔符、
管道/重定向/分号等标记，最多 20 条）；传给 `handoff_brief` 前还会再过滤掉含 shell
命令词或绝对路径的条目，完整列表仍保留在破坏记录与任务状态中。

### 2.4 只读默认与状态

- `evaluate(root, ...)`：纯只读投影，返回 `aep-evolution-eval-v1`，
  包含 `pending_results`、`actions`（`DRY_RUN` / `NO_CATFISH_CANDIDATE` /
  `NO_CANDIDATE`）与模拟后的 `tasks`，不写任何文件。
- `process(root, apply=False, ...)`：默认只读；`apply=True` 时在
  `evolution/.lock` 内处理未处理事件、写挑战/归档/破坏记录/任务状态/公告，
  并更新 `evolution/state.json` 的 `processed_events`（最多保留 500 条，幂等不重放）。
- `run_loop(root, apply=False, once=True, ...)`：单次或 `--watch` 循环
  （按 `shared_feed` 指纹等待变化），输出一行 `EVOLUTION_PASS` JSON。

```bash
# 只读评估（默认）
aep --coord-root <COORD> coord-evolution-loop --once
# 显式落地挑战/破坏
aep --coord-root <COORD> coord-evolution-loop --once --apply --threshold 3
# 持续观察
aep --coord-root <COORD> coord-evolution-loop --watch --apply --interval 2
```

---

## 3. 零依赖 Windows 本地控制塔（`cockpit_server.py`）

### 3.1 绑定与鉴权

- **只监听 `127.0.0.1`**：`create_server` 对任何其它 host 直接抛 `ValueError`；
  `--port 0` 由系统分配空闲端口。
- 每次启动生成随机 `token`（也可 `--token` 固定，便于本地脚本测试）；首页把 token
  以 JS 字符串嵌入（`const TOKEN = "..."`），页面无任何外部 CDN/字体/脚本依赖。
- 所有 `POST` 必须带 `X-Cockpit-Token` 请求头，使用 `hmac.compare_digest` 比较，
  缺失或不匹配一律 `403 {"error": "FORBIDDEN"}`。`GET` 全部只读。

### 3.2 HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/`、`/index.html` | 单文件内嵌 HTML/CSS/JS 控制台（3 秒轮询 `/api/state`） |
| GET | `/api/state` | 只读聚合：`liveness` 四态矩阵、`feed`、`tasks`、`claims`、`approvals`、`roles`、`commander_pool`、`hold`、`summary` |
| GET | `/api/health` | `{"schema": "aep-cockpit-v1", "ok": true}` |
| POST | `/api/approvals/<id>/approve` | 调用 `approvals.approve`；`ALREADY_DECIDED` → 409，其它 `ApprovalError` → 400 |
| POST | `/api/approvals/<id>/reject` | 调用 `approvals.reject`；同上 |
| POST | `/api/hold` | 合上全局熔断，写 `cockpit/hold.json` 并追加 `cockpit/hold_audit.jsonl` |
| POST | `/api/resume` | 解除全局熔断，同样留审计 |

请求体 JSON：`{"actor": "human", "note": "...", "reason": "..."}`（`note`/`reason` 二选一即可）。
`collect_state` 的 `summary` 含 `agents/online_idle/quota_exhausted/tasks/claims/
pending_approvals/feed_events/held`。

### 3.3 紧急全局熔断（HOLD / Resume）

- `set_hold(root, held, actor=, reason=, now=)` 在 `cockpit/.lock` 内原子写
  `cockpit/hold.json`（`schema: aep-global-hold-v1`），并追加
  `cockpit/hold_audit.jsonl`（`action: HOLD | RESUME`）。
- `wake_daemon.watch_pass` 每轮先查 `cockpit_server.is_held(root)`：处于 HOLD 时
  不唤醒任何人、不写 `wake_watch_state.json`，返回 `held: true`、`woken: 0`、
  每个 `ONLINE_IDLE` 记为 `{"action": "skipped", "reason": "global-hold"}`。
- 熔断只停「唤醒派工」，不会自动取消已发出的指令或修改审批记录。

### 3.4 命令

```bash
aep --coord-root <COORD> coord-cockpit --port 8765 --workspace <W>
# 启动时 stdout 打印一行 LISTENING JSON（含 url 与 token），Ctrl+C 退出
aep --coord-root <COORD> coord-cockpit --state-only --workspace <W>
# 只打印一次只读快照后退出
```

---

## 4. Windows 只读诊断（`aep doctor --windows-probe`）

`windows_probe_doctor.probe(root, ...)` 返回 `aep-doctor-windows-probe-v1`：

| 检查 | required | 说明 |
| --- | --- | --- |
| `platform` | 是 | 是否 Windows（`sys.platform` 以 `win` 开头） |
| `uia` | 否 | `uiautomation` 是否可导入（Layer 1 输入框/对话文本） |
| `ocr` | 否 | `rapidocr_onnxruntime` 是否可导入（Layer 2 兜底） |
| `screenshot` | 否 | Windows 上 Pillow `ImageGrab` 是否可导入 |
| `clipboard` | 是 | `OpenClipboard` 是否成功（同完整性级别） |
| `powershell_policy` | 是 | `Get-ExecutionPolicy` 不是 `Restricted`/`AllSigned` |
| `roles_json` | 是 | `shared/roles.json` 存在、可解析、schema 正确、三个池非空且声明了 commander |

- `ok = 所有 required 检查通过`；
  `ready = ok and (uia or ocr)`——没有 UIA 也没有 OCR 时物理投递无法到达
  `DELIVERY_VERIFIED`，因此 `ready` 为 false。
- 每项检查带 `detail` 与可执行的 `fix`（如 `pip install uiautomation`、
  `pip install rapidocr_onnxruntime`、`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`、
  `--roles-scaffold` 修复 roles 配置）；顶层 `guidance` 汇总所有未通过项的修复指引。
- 所有探测函数可注入（测试不启动 PowerShell、不碰桌面），任何回调异常都会转成
  该检查 `status="missing"` / `"invalid"` 而不是抛出。

```bash
aep --coord-root <COORD> doctor --windows-probe
```

---

## 5. 测试与棘轮

- 新增 66 个单元测试：
  - `tests/test_evolution_loop.py`（22）：事件记录、只读 `evaluate`/`process`、
    鲶鱼挑战、连续失败与阈值、创造性破坏归档/释放租约/任务状态/交接简报、
    池排除、幂等、shell 词过滤、CLI。
  - `tests/test_wake_resume.py`（12）：`resume_hint` 公告、拒绝无 hint、
    无 owner 目标为空、`resume_hint_for` 状态/目标/消费校验、`wake_text`、
    `handoff_for_resume`、`watch_pass` 注入 brief 与 dry-run、`PolicyExecutor`
    一次性消费、`handoff_brief` 校验。
  - `tests/test_cockpit.py`（14）：`collect_state` 只读聚合、hold 审计、
    loopback 限制、页面自包含与 token 嵌入、HTTP GET/POST、CSRF 403、
    审批流转 200/409/400、HOLD/Resume、`watch_pass` 熔断、CLI `--state-only`、
    `serve` 启动行。
  - `tests/test_windows_probe_doctor.py`（18）：ready/not-ready 判定、
    UIA/OCR 组合、各检查失败与异常、roles 健康度（缺失/损坏/不完整/schema）、
    指引文案、`doctor --windows-probe` CLI。
- 文档棘轮：manifest 重生成后为 **137 命令 / 82 有说明 / 55 未记录**；
  `tests/test_skill_manifest.py::UNDOCUMENTED_CEILING` 从 **59 降到 55**
  （本轮补齐 `coord-status`、`coord-digest`、`coord-send` 三条既有命令的
  定义处说明，并新增 2 条命令带完整 help/description）。

---

## 6. 已知边界

1. `coord-evolution-loop --watch` 的循环依赖共享日志指纹轮询，不替代操作系统级
   服务托管；长时间无人值守建议用任务计划/守护进程托管 `coord-watch`、
   `coord-evolution-loop --watch` 与 `coord-cockpit`。
2. `cockpit_server` 的 token 随进程随机生成，进程重启后旧页面需刷新重新获取；
   `--token` 固定值只建议在本地受控脚本/测试中使用。
3. 全局熔断只阻止 `coord-watch` 唤醒；直接调用 `coord-send --dispatch` 或人工执行
   仍会行动，紧急情况下仍需人工确认。
4. `resume_hint` 注入发生在 `coord-watch` 唤醒时；若执行者不读取 brief 中的
   `approval_id`，任务仍会停在原确认点，不会自动放行。
5. `windows_probe_doctor` 只读探测，不会自动安装依赖或修改执行策略；`fix` 字段
   给出的是需要人工执行的命令。
6. 创造性破坏选择新候选者时优先 `ONLINE_IDLE`，但若探测失败或无人在线会回退到
   `pools.executor` 池首；它不保证候选者已读 brief，仍需 `coord-watch` 唤醒与
   `coord-claim` 确认。
