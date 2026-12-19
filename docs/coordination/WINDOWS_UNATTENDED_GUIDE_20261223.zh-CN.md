# Windows 11 多厂商 Agent 无人值守实战配置指南（v0.7.24）

本指南给出一套从零到可运行的开箱流程：在 Windows 11 上把 **Claude Code / Codex /
Qoder / 本地模型** 接入同一个协调区（`shared/roles.json`），用一体化守护
`coord-supervisor` 一键拉起 `coord-watch`（唤醒）、`coord-evolution-loop`
（进化引擎）与 `coord-cockpit`（本地控制塔），并用 `coord-federate` 只读聚合
远端算力节点的快照。

> 约定：下文用 `<COORD>` 表示协调区根目录（存放 `shared/`、`task_states/`、
> `approvals/`、`claims/` 等），`<W>` 表示业务工作区（含 `runtime/events.jsonl`）。
> **全局参数 `--coord-root` 必须写在子命令之前**：
> `aep --coord-root <COORD> <子命令> ...`。

---

## 0. 前置条件

1. Windows 11，Python 3.10+（建议直接用项目自带便携 Python）。
2. 至少一个可启动的客户端：Claude Code、Codex CLI、Qoder，或本地模型
   （Ollama / llama.cpp / vLLM 等）。
3. 可选观测依赖（强烈建议至少装一个）：
   - Layer 1（首选，读输入框/最近消息文本）：`pip install uiautomation`
   - Layer 2（UIA 树为空时局部 OCR）：`pip install rapidocr_onnxruntime pillow`
4. 无人值守的 PowerShell 执行策略：`RemoteSigned`（见下一节修复指引）。

---

## 1. 第一步：环境自检（只读）

```powershell
aep --coord-root <COORD> doctor --windows-probe
```

输出为 JSON（`schema: aep-doctor-windows-probe-v1`），重点看：

- `ok`：所有 **required** 检查是否通过（`platform` / `clipboard` /
  `powershell_policy` / `roles_json`）。
- `ready`：`ok` 且（`uia` 或 `ocr` 至少一个可用）。**`ready: false` 时物理投递
  无法到达 `DELIVERY_VERIFIED`**，`coord-watch` 的唤醒会被判失败并触发退避。
- `checks[]`：每项带 `ok`、`status`、`detail`、`fix`。
- `guidance[]`：所有未通过项的可执行修复命令汇总。

常见修复：

| 检查 | 症状 | 修复 |
| --- | --- | --- |
| `uia` | `uiautomation not installed` | `pip install uiautomation` |
| `ocr` / `screenshot` | `rapidocr_onnxruntime not installed` / Pillow 缺失 | `pip install rapidocr_onnxruntime pillow` |
| `powershell_policy` | `ExecutionPolicy=Restricted` / `AllSigned` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` |
| `clipboard` | `OpenClipboard returned false` | 关掉占用剪贴板的管理器；让诊断/控制塔与目标窗口**同一完整性级别**（不要一个提权一个不提权） |
| `roles_json` | `roles.json missing` / `incomplete` | 下一节用 `--roles-scaffold` 生成或手工补全 |

> `--windows-probe` 是纯只读探测：不会安装依赖、不会改执行策略、不会碰桌面。

---

## 2. 第二步：初始化协调区与 `shared/roles.json`

### 2.1 生成角色脚手架

新工作区：

```powershell
aep workspace-init --workspace <W> --coord-dir <COORD> --roles-scaffold --commander codex
```

已有协调区迁移（只补缺失文件，不覆盖已有手改配置）：

```powershell
aep --coord-root <COORD> coord-migrate --apply --roles-scaffold --commander codex
```

`roles_scaffold.ensure_scaffold` 只在 `shared/roles.json` 不存在时写入；已有文件会
原样保留（返回 `created: false`）。

### 2.2 多厂商角色表示例

编辑 `<COORD>/shared/roles.json`（agent 名必须匹配 `[a-z][a-z0-9_-]{0,63}`）：

```json
{
  "schema": "aep-roles-v1",
  "updated_at": "2026-12-23T00:00:00+00:00",
  "note": "Candidate pools only; real availability comes from coord-liveness.",
  "roles": {
    "codex": "commander"
  },
  "pools": {
    "commander": ["codex"],
    "executor": ["claude_code", "qoder", "codex", "local_qwen"],
    "catfish": ["claude_code", "qoder"]
  },
  "agents": {
    "codex": {"role": "commander"},
    "claude_code": {"role": "executor"},
    "qoder": {"role": "executor"},
    "local_qwen": {"role": "executor"}
  }
}
```

说明：

- `pools` 是**候选顺位表**，不代表在线；真实可用性由 `coord-liveness` 依据
  心跳新鲜度、进程存活、活跃租约与 quota 信号判定四态：
  `ONLINE_IDLE` / `BUSY_GENERATING` / `QUOTA_EXHAUSTED` / `OFFLINE_STALE`。
- `pools.commander` 决定 `coord-failover` 的指挥官顺位；`pools.catfish` 供
  `evolution_loop` 选证伪者（会自动排除提交结果的人自己）；`pools.executor`
  供创造性破坏选新候选者（会自动排除失败者）。
- `roles` 里声明 commander 后，`coord-failover` 无需每次传 `--role commander`。
- 角色表健康度可直接用 `doctor --windows-probe` 的 `roles_json` 检查。

---

## 3. 第三步：接入四类客户端

### 3.1 统一契约：唤醒适配器（wake adapter）

`coord-watch` 只通过适配器唤醒 agent，不直接操控界面。适配器约定：

- 路径：`<COORD>/wake_adapters/<agent>.ps1`（若仓库 `coordination/ui_profiles/<agent>.json`
  存在，则走 `<COORD>/wake_adapters/ui_fallback.ps1`）。
- 调用方式：`pwsh -NoProfile -ExecutionPolicy Bypass -File <adapter> -WakeFile <wake.json>`。
- `wake.json` 关键字段：`id`、`type="wake_request"`、`to`、`sender="coord-watch"`、
  `task`、`reason`、`deliver_text`（实际要投递的文本）、`at`。
- stdout **最后一行**打印一个 JSON 对象，二选一：
  1. 结构化投递证据（推荐，能走到 `DELIVERY_VERIFIED`）：
     ```json
     {"action": "type", "dispatched": true, "marker": "AEP-WAKE-<id>",
      "expected_hwnd": 123456,
      "before_probe": {"window_present": true, "target_hwnd": 123456, "foreground_hwnd": 123456,
                       "window_title": "Qoder", "composer_text": "", "conversation_text": "old", "clipboard_text": null},
      "after_probe":  {"window_present": true, "target_hwnd": 123456, "foreground_hwnd": 123456,
                       "window_title": "Qoder", "composer_text": "", "conversation_text": "old\nAEP-WAKE-<id>", "clipboard_text": null}}
     ```
     `coord-watch` 用 `physical_delivery.build_receipt` 判定：marker 出现在
     `after_probe.conversation_text` 才算 `DELIVERY_VERIFIED` → 路由记 `DELIVERED`；
     只在输入框出现算 `DISPATCHED` → `INPUT_SUBMITTED`（仍按失败计入退避）；
     `dispatched: false` 或证据缺失 → `FAILED`。
  2. 简单回执：`{"status": "DELIVERED", "method": "...", "task_delivered": true, "agent_accepted": true}`
     （只作为适配器报告，不如结构化证据可信）。

> 适配器不要阻塞超过 60 秒（`coord-watch` 的单次调用超时）。失败时输出
> `{"dispatched": false, "error": "<原因>", "before_probe": {...}, "after_probe": null, "marker": "..."}`
> 并返回非零退出码，`coord-watch` 会累计失败次数并按 30s/60s/120s… 退避，3 次后
> 标记 blocked 并触发 `failover`。

### 3.2 Claude Code（agent：`claude_code`）

- 在工作区启动 Claude Code 并保持会话常驻（或由适配器以非交互 CLI 方式执行一次
  指令并把结果写回工作区）。
- 编写 `<COORD>/wake_adapters/claude_code.ps1`：
  1. 读取 `-WakeFile` JSON，取 `deliver_text`；
  2. 聚焦 Claude Code 窗口（优先用 `expected_hwnd` 校验，不要盲点前台窗口）；
  3. 用 UIA 定位输入框写入并发送，或调用本地 CLI 投递；
  4. 发送前后各取一次观测快照（`before_probe` / `after_probe`），确保
     `after_probe.conversation_text` 含 marker；
  5. 最后一行打印结构化证据 JSON。
- 让 Claude Code 的常驻循环写入 presence 心跳（例如 `aep coord-live serve --agent claude_code ...`
  或客户端集成的心跳），之后 `coord-liveness` 才会把它判为 `ONLINE_IDLE`。

### 3.3 Codex（agent：`codex`）

- 在 `<W>` 启动 Codex CLI 会话（或让适配器用 `codex` CLI 以非交互方式运行提示词）。
- `<COORD>/wake_adapters/codex.ps1`：读 `-WakeFile` → 运行/聚焦 Codex →
  取 `before_probe`/`after_probe` → 打印结构化证据 JSON。
- Codex 若作为 commander，请确保 `roles.json` 的 `pools.commander` 首项是 `codex`，
  这样额度耗尽时 `coord-failover` 会按顺位交接。

### 3.4 Qoder（agent：`qoder`）

- Qoder 窗口支持 UIA，适配器应使用 `transport: "uia"` 读取输入框与最近消息，
  生成 `before_probe` / `after_probe`。
- 若 Qoder 是 Electron/WebView2 且 UIA 树为空，退回 Layer 2：用
  `rapidocr_onnxruntime` + Pillow 截图对底部输入区与对话区做局部 OCR，把识别结果
  填入 `composer_text` / `conversation_text`（`windows_observer.py` 已封装该分层逻辑）。
- 遇到 `Rate limit` / `Usage limit` / `额度` / `配额` 字样时，用
  `windows_observer.apply_quota_signal(root, agent, observation)` 写 quota 信号，
  随后 `coord-liveness` 会显示 `QUOTA_EXHAUSTED`，`coord-watch` 会走 failover。

### 3.5 本地模型（agent：`local_qwen`）

- 用 Ollama / llama.cpp / vLLM 暴露本地 HTTP 或 CLI；适配器把 `deliver_text`
  写入任务文件或直接调用本地推理 CLI，把结果落到 `<W>` 的产物文件。
- 因为本地模型通常没有桌面窗口，`before_probe` / `after_probe` 可用文件/日志
  观测构造（`conversation_text` 放任务日志尾部并包含 marker），保证
  `DELIVERY_VERIFIED` 判定成立。
- 在 `roles.json` 中放入 `pools.executor`（可另放一个本地模型实例到
  `pools.catfish` 做低成本证伪）。

### 3.6 验收在线状态

```powershell
aep --coord-root <COORD> coord-liveness --workspace <W>
```

逐个确认目标 agent 为 `ONLINE_IDLE`；`QUOTA_EXHAUSTED` 表示额度信号生效；
`OFFLINE_STALE` 表示心跳过期或进程已退出。

---

## 4. 第四步：一键启动无人值守三件套（`coord-supervisor`）

v0.7.24 起推荐用**一体化守护托管器** `coord-supervisor` 拉起并看护三个子组件
（`wake` = `coord-watch`、`evolution` = `coord-evolution-loop --watch`、
`cockpit` = `coord-cockpit`），不再需要手工开三个终端。

### 4.0 一体化启动与状态查看

```powershell
# 一键常驻（进化引擎默认只读评估；cockpit 使用随机 token）
aep --coord-root <COORD> coord-supervisor --workspace <W> --port 8765

# 需要进化引擎真正落地挑战/创造性破坏时
aep --coord-root <COORD> coord-supervisor --workspace <W> --port 8765 --evolution-apply

# 只跑其中两个组件
aep --coord-root <COORD> coord-supervisor --workspace <W> --no-evolution
aep --coord-root <COORD> coord-supervisor --workspace <W> --no-cockpit

# 只读查看健康度（Windows 托盘 aep-tray 直接读这份 JSON）
aep --coord-root <COORD> coord-supervisor status --json
aep --coord-root <COORD> coord-supervisor status

# 外部停止信号（等价于 Ctrl+C / SIGTERM）
aep --coord-root <COORD> coord-supervisor stop --reason "maintenance"
```

- **单实例**：`supervisor/supervisor.lock`（`SingleInstanceLock`）；第二次启动打印
  `{"status": "ALREADY_RUNNING"}` 并以退出码 3 结束，不会拉起第二套子进程。
- **子进程隔离与日志**：每个子进程在独立进程组启动（Windows `CREATE_NEW_PROCESS_GROUP`），
  stdout/stderr 追加到 `supervisor/logs/<component>.log`。
- **崩溃自愈与退避**：子进程异常退出写 `supervisor/audit.jsonl`（`component_exited`，
  含 `exit_code`、`uptime_seconds`、`failures`、`backoff_seconds`、`next_restart_at`），
  按 `min(30s, 1s × 2^(failures-1))` 退避后原地拉起；运行时长 ≥ 60s 再退出的子进程
  会把失败计数重置为 1。
- **级联优雅退出**：`Ctrl+C`/`SIGTERM` 或 `stop.json` 停止信号触发：先 `terminate()`
  并等待 5s 宽限，超时后整棵进程树强杀（Windows `taskkill /PID <pid> /T /F`，
  POSIX `killpg`），绝不留孤儿进程；结束后 `supervisor/stop.json` 自动清除。
- **状态聚合**：`supervisor/state.json` 原子写入，记录每个组件的 `status`
  （`pending/running/backoff/stopped/disabled`）、`pid`、`restarts`、`failures`、
  `last_exit_code`、`last_error`、`next_restart_at`，以及 `cockpit` 的 `url`、
  `token` 与 `token_hint`。`status` 只读，合并 `state.json` 与实时 pid 存活检查，
  输出 `running`、各组件 `alive`、`cockpit.url`、`cockpit.token`、`audit_tail`。
- 托盘点读法：解析 `coord-supervisor status --json` 的 `running`、
  `components.*.alive` 与 `cockpit.url`/`cockpit.token_hint` 即可，无需解析日志。

下面 4.1–4.3 是三个子组件的单独调试方式与各自参数（`coord-supervisor` 内部即按这些
参数构造子进程 argv）。

### 4.1 终端 A：事件驱动唤醒器 `coord-watch`

```powershell
# 先干跑：只报告会唤醒谁，不投递、不写状态
aep --coord-root <COORD> coord-watch --workspace <W> --once --dry-run

# 正式常驻
aep --coord-root <COORD> coord-watch --workspace <W> --interval 2
```

- 监听 `shared_feed` 变化与定向鲶鱼挑战，只唤醒 `ONLINE_IDLE` 的 agent；
- 单实例文件锁：重复启动返回 `ALREADY_RUNNING`（退出码 3）；
- 每次成功唤醒进入冷却（默认 30s，`--cooldown` 可调）；连续失败 3 次
  （`--max-failures`）标记 blocked 并自动 `failover`；
- 处于全局 HOLD 时整轮跳过并返回 `held: true`，不写状态文件。

### 4.2 终端 B：本地控制塔 `coord-cockpit`

```powershell
aep --coord-root <COORD> coord-cockpit --port 8765 --workspace <W>
```

启动后 stdout 打印一行 `LISTENING` JSON（含 `url` 与本次随机 `token`）。用本机
浏览器打开 `http://127.0.0.1:8765/` 即可看到：

- **在线矩阵**：四态、当前指挥官、活跃租约、进程 pid/存活；
- **待人工审批**：确认问句、规则、风险级别（floor）、允许标签，网页直接
  **Approve / Reject**；
- **任务与租约**：`task_states` 与 `claims`；
- **共享信息流**：可按 全部 / 用户指令 / 模型回复 / 公告挑战 / 结果 过滤；
- **联邦节点（Remote Peers）**：折叠面板，展示 `coord-federate pull` 拉回的远端快照
  （在线矩阵摘要、任务/租约/审批计数、验证回执数与 `FRESH`/`STALE` 标记）；
- 顶部 **HOLD / Resume** 紧急全局熔断开关。

只读快照（不启动服务）：

```powershell
aep --coord-root <COORD> coord-cockpit --state-only --workspace <W>
```

安全约束：服务**只允许绑定 `127.0.0.1`**（其它 host 直接报错）；所有 POST 必须
携带页面内嵌的 `X-Cockpit-Token` 请求头，缺失/错误返回 403；审批按钮底层调用
`approvals.approve/reject` 的加锁哈希链实现，不绕过审计。

### 4.3 终端 C：自主进化循环 `coord-evolution-loop`

```powershell
# 只读评估（默认，不写任何文件）
aep --coord-root <COORD> coord-evolution-loop --once --workspace <W>

# 显式落地：挑战 + 3 次失败触发创造性破坏
aep --coord-root <COORD> coord-evolution-loop --watch --apply --threshold 3 --workspace <W>
```

- 已验证的 `agent_result` → 向 `pools.catfish` 发 `CATFISH_CHALLENGE`（写
  `legion/challenges/<id>.json` + 共享公告），`coord-watch` 会唤醒鲶鱼；
- 同一任务连续失败达到阈值 → 归档 `evolution/archive/<task>/<id>.json`、
  释放失败者租约、重置任务状态并带 `negative_constraints` 调度新候选者，
  写 `evolution/destructions/<id>.json` 与 `[CREATIVE_DESTRUCTION]` 公告；
- `evolution/state.json` 记录已处理事件，重复运行不会重复发挑战或重复破坏。

---

## 5. 第五步：人工审批与自动续跑（「点一下批准 → 后台自动续跑」）

1. 受管执行器在安全门触发 `NEEDS_CONFIRMATION`：写
   `<COORD>/approvals/<id>.json`，任务置 `blocked`，共享信息流出现阻断公告。
2. 人类在控制塔网页点 **Approve**（或命令行）：
   ```powershell
   aep --coord-root <COORD> coord-approvals list --json
   aep --coord-root <COORD> coord-approvals approve --id <ID> --actor human --note "ok"
   aep --coord-root <COORD> coord-approvals reject  --id <ID> --actor human --note "unsafe"
   ```
3. 通过后：`approvals/decided/<id>.json` 一次性写入、哈希链审计追加、
   `task_states/<T>.json` 解除 blocked、共享公告携带
   `resume_hint = {approval_id, task_id, target_agent}`。
4. `coord-watch` 下一轮读到该公告：校验审批为 `APPROVED` 且未消费、目标匹配后，
   在唤醒文本追加 `[resume approval_id=... task=...]`，并在唤醒结果的
   `handoff`（交接简报）里注入 `approval_id` 与一次性 `resume` 说明。
5. 执行器读取简报，把 `approval_id` 传给 `PolicyExecutor(approval_root=<COORD>,
   approval_id=<id>)`，`consume_token` 消费一次后越过原拦截点；同一 token 再次使用
   会被拒绝（`APPROVAL_ALREADY_CONSUMED`），规则不会被永久豁免。
6. 拒绝：任务保持 `blocked`（`blocked_reason=APPROVAL_REJECTED...`），公告不带
   `resume_hint`，token 永远无法消费。
7. 若交接简报带 `subagent_fanout`（创造性破坏重构派单或鲶鱼挑战默认
   `required: true`），接手模型应先在自身会话内按 `implementer` / `verifier` /
   `self_critic` 裂变求证（每个 subagent 至少一份可复现证据），再把收敛后的
   `agent_result` 提交到总线；subagent 不持有 AEP 身份、不得 claim/签 ACK/对外发消息。

---

## 6. 跨机只读联邦（`coord-federate` + Remote Peers 面板）

远端算力机或另一个工作区只需导出一次只读快照：

```powershell
# 在远端机器执行（只读，不启动服务）
aep --coord-root <REMOTE_COORD> coord-cockpit --state-only --workspace <REMOTE_W> > remote-cockpit.json
```

把该 JSON 放到共享目录/HTTP 可读位置后，在本地拉取：

```powershell
# 本地文件
aep --coord-root <COORD> coord-federate pull --peer-name gpu-01 --source D:\share\remote-cockpit.json

# 共享目录（自动找 cockpit-state.json / state.json / snapshot.json / <peer>.json）
aep --coord-root <COORD> coord-federate pull --peer-name gpu-01 --source \\host\share\aep

# 远端只读 HTTP 快照
aep --coord-root <COORD> coord-federate pull --peer-name gpu-01 --source http://10.0.0.5:8765/api/state

# 只读列出已拉取的节点（含 FRESH/STALE 与来源哈希）
aep --coord-root <COORD> coord-federate list --json
```

- **严格只读**：只做 GET/读文件；只写 `federation/peers/<peer_name>.json`（原子写入）
  与 `federation/pull_receipts.jsonl`（追加回执），绝不触碰本地核心账本
  （`messages/`、`task_states/`、`claims/`、`approvals/`、事件日志）。
- **Schema 门禁**：快照必须是 `schema: aep-cockpit-state-v1`，且含 `liveness` /
  `feed` / `summary` / `at`；不合法直接拒绝且不落盘。
- **来源哈希**：对抓取的原始字节计算 SHA-256，写入节点记录 `source_sha256` 与回执。
- **Cockpit 展示**：本地 `coord-cockpit` 页面底部的「联邦节点（Remote Peers）」折叠
  面板直接读取 `peers`，超过 6 小时的快照标 `STALE`。
- **边界**：联邦是单向拉取与展示，不转发审批、不唤醒远端、不合并账本。

---

## 7. 紧急全局熔断

- 网页顶部点 **HOLD**（或 `POST /api/hold`）→ 写 `<COORD>/cockpit/hold.json` 并
  追加 `<COORD>/cockpit/hold_audit.jsonl`；
- `coord-watch` 立即停止一切唤醒（返回 `held: true`，结果里每个空闲 agent 记为
  `skipped/global-hold`），不会继续派工或消耗额度；
- 处理完毕后点 **Resume**（或 `POST /api/resume`）恢复，审计里保留 `HOLD` / `RESUME`
  两条记录；
- 熔断只停自动唤醒，不撤销已发出指令；紧急情况仍需人工检查正在运行的客户端。

---

## 8. 验收清单（上线前逐条打勾）

- [ ] `aep --coord-root <COORD> doctor --windows-probe`：`ok: true`、`ready: true`
- [ ] `shared/roles.json`：三个池非空、已声明 commander、`roles_json` 为 `ok`
- [ ] `coord-liveness --workspace <W>`：每个目标 agent 为 `ONLINE_IDLE`
- [ ] `coord-watch --once --dry-run`：能看到预期的唤醒事件且无报错
- [ ] `coord-cockpit`：`/api/health` 返回 `ok: true`；页面能打开且无外部资源请求
- [ ] 审批演练：制造一次 `NEEDS_CONFIRMATION` → 网页 Approve → 信息流公告含
      `resume_hint` → `coord-watch` 唤醒结果的 `handoff.approval_id` 正确 →
      `PolicyExecutor` 消费成功且重放被拒
- [ ] 熔断演练：网页 HOLD → `coord-watch --once` 返回 `held: true` 且 `woken: 0`
      → Resume 后恢复
- [ ] 进化演练：提交一条带证据的 `agent_result` → `coord-evolution-loop --once --apply`
      生成 `CATFISH_CHALLENGE`；同一任务连续 3 次失败 → 生成归档与
      `CREATIVE_DESTRUCTION` 且原租约释放；破坏交接简报 `handoff.subagent_fanout.required == true`
- [ ] 守护演练：`coord-supervisor --workspace <W>` 启动 → `coord-supervisor status --json`
      三组件 `running` 且 `cockpit.url`/`token` 可见；杀掉任一子进程后
      `supervisor/audit.jsonl` 出现 `component_exited` 且退避后自动重启；
      `coord-supervisor stop` 后所有子进程退出、`state.json` 为 `stopped`、`stop.json` 已清除
- [ ] 联邦演练：远端导出 `coord-cockpit --state-only` → 本地 `coord-federate pull` →
      `coord-federate list` 含 `source_sha256`；Cockpit 页面「联邦节点」面板可见该节点

---

## 9. 排障速查

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `coord-watch` 一直 `woken: 0` | agent 不是 `ONLINE_IDLE`（无心跳/进程不在/quota 信号/被 blocked） | `coord-liveness` 看 `reason`；补心跳；若被 blocked，删除 `<COORD>/liveness/blocked/<agent>.json` 并清掉 `<COORD>/wake_watch_state.json` 里该 agent 的 `blocked` 标记后重试 |
| 唤醒 3 次后 agent 被 blocked | 适配器没有输出结构化证据或 marker 未出现在对话里 | 用 `doctor --windows-probe` 确认 UIA/OCR；检查 `after_probe.conversation_text` 是否含 marker |
| `doctor --windows-probe` 显示 `ready: false` | 缺 `uiautomation` 且缺 `rapidocr_onnxruntime`+Pillow | 按 `guidance` 安装依赖 |
| `powershell_policy` 不 ok | 执行策略为 `Restricted`/`AllSigned` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` |
| `clipboard` 不 ok | 其它程序占用剪贴板，或权限级别不同 | 关闭剪贴板管理器；让控制塔/适配器与目标窗口同级 |
| 审批后任务仍不动 | 执行器没读 brief 里的 `approval_id`，或目标不匹配 | 检查唤醒结果 `handoff.approval_id` 与 `task_id`；确认 `PolicyExecutor` 传了 `approval_root`/`approval_id` |
| 审批 token 被拒 `ALREADY_DECIDED` / `APPROVAL_ALREADY_CONSUMED` | 重复审批或重复使用一次性凭证 | 重新发起确认请求；不要复用旧 token |
| `coord-cockpit` 启动报 host 错误 | 只允许 `127.0.0.1` | 改回 `--host 127.0.0.1`（默认值） |
| `coord-evolution-loop` 没产生挑战 | 默认只读；或 catfish 池为空/只剩来源 agent | 加 `--apply`；检查 `pools.catfish` 与 `roles_json` 健康度 |
| 创造性破坏后没人接手 | 没有 `ONLINE_IDLE` 候选，回退到池首但未被唤醒 | 检查 `pools.executor`、在线状态与 `coord-watch` 是否被 HOLD |
| `coord-supervisor` 退出码 3 / `ALREADY_RUNNING` | 已有实例持有 `supervisor/supervisor.lock` | `coord-supervisor status` 确认在跑；要重启先 `coord-supervisor stop` 等它退出，不要删锁文件 |
| 某个组件反复 `backoff` | 子进程启动即崩（参数错/端口占用/依赖缺失） | 看 `coord-supervisor status --json` 的 `last_error` 与 `supervisor/logs/<component>.log`；`audit_tail` 里有 `exit_code` 与退避时间 |
| `coord-supervisor status` 显示 `running: false` 但状态文件是 `running` | 记录的 supervisor pid 已不在（被强杀/机器重启） | 重新启动 `coord-supervisor`；旧 `state.json` 只用于展示，不影响新实例 |
| `coord-federate pull` 报 schema 不支持 | 源不是 `coord-cockpit --state-only` 导出的 `aep-cockpit-state-v1` | 让远端重新导出只读快照；本命令不做格式猜测 |
| Cockpit 联邦面板为空或 `STALE` | 还没拉取，或快照超过 6 小时未更新 | `coord-federate pull` 重新拉取；`coord-federate list` 看 `snapshot_at` |

---

## 10. 安全与边界提醒

1. **本地回环**：`coord-cockpit` 只监听 `127.0.0.1`；不要把端口反向代理到公网。
   `--token` 固定值仅用于本地受控脚本/测试，日常让进程随机生成。
2. **一次性凭证**：审批通过只解锁那一步（同一 task/step/operation/rule），
   不是永久豁免规则；请求记录不可改写，决策与消费均为 write-once 文件。
3. **熔断是自动唤醒的总闸**：HOLD 期间 `coord-watch` 不派工，但不会替你取消已经
   在客户端里运行的会话。
4. **创造性破坏会归档并释放租约**：它会删除失败者的 `claims/<TASK>/owner.json`
   （仅当 owner 匹配），把任务重置为 `ready` 并交给新候选者；失败现场保存在
   `evolution/archive/` 中可追溯。
5. **不要把真实凭据写进 `roles.json` 或交接简报**：角色表只放候选池与角色声明；
   简报会过滤路径与 shell 命令标记，但不应把密钥塞进失败原因或 `negative_constraints`。
