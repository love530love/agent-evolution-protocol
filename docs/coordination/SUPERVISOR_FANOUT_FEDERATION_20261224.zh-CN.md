# v0.7.24：一体化守护托管、Sub-Agent 裂变契约与跨机只读联邦

本轮不新增治理概念，只解决 Windows 实机长期无人值守时的**运维一体化**与
**多厂商并发深度**两件事，并补上「本地控制塔 + 远端算力机」的只读聚合视图。

| 任务 | 交付 | 入口 |
| --- | --- | --- |
| 1 | 一体化守护托管器 | `coordination/coord_supervisor.py` · `aep coord-supervisor` |
| 2 | Sub-Agent 裂变契约 | `role_contract.subagent_fanout_spec` · `handoff_brief(..., subagent_fanout=)` · 模板/AGENTS.md |
| 3 | 跨机只读联邦 | `coordination/federation_sync.py` · `aep coord-federate` · Cockpit Remote Peers 面板 |
| 4 | 测试、文档棘轮与发版 | 80 个新测试 · 未记录命令 55 → 44 · v0.7.24 |

---

## 1. 一体化守护托管器（`coord_supervisor.py` + `aep coord-supervisor`）

### 1.1 为什么模块叫 `coord_supervisor.py`

仓库里早已存在 `coordination/supervisor.py`：它是旧的 commander-tick 监督器，写
`runtime/aep-supervisor.heartbeat.json`，被 `resident_guardian.py`、`commander`
与既有测试引用。本轮不改它的契约，因此新的进程看门狗命名为
`coord_supervisor.py`，CLI 子命令为 `coord-supervisor`，状态目录独立在
`<COORD>/supervisor/`，两者互不覆盖。

### 1.2 目录布局

```
<COORD>/supervisor/
  supervisor.lock          # SingleInstanceLock（单实例）
  state.json               # 原子写入的聚合状态（schema aep-coord-supervisor-state-v1）
  audit.jsonl              # 追加式审计（schema aep-coord-supervisor-audit-v1）
  stop.json                # 外部停止信号（schema aep-coord-supervisor-stop-v1）
  logs/<component>.log     # 子进程 stdout/stderr
```

### 1.3 子进程契约

`build_commands()` 为每个启用的组件构造 argv：

| 组件 | 子命令 | 关键参数 |
| --- | --- | --- |
| `wake` | `coord-watch` | `--workspace <W> --interval <秒>` |
| `evolution` | `coord-evolution-loop` | `--watch --interval <秒> --threshold <N> --workspace <W>`（`--evolution-apply` 时追加 `--apply`） |
| `cockpit` | `coord-cockpit` | `--host 127.0.0.1 --port <P> --workspace <W> [--token <T>]` |

- 统一用 `[python, "-m", "agent_evolution_protocol", "--coord-root", <root>, <子命令>, ...]`；
  `_child_env()` 在 src 布局下把包父目录注入 `PYTHONPATH`，子进程不依赖当前 shell 环境。
- `--no-cockpit` / `--no-evolution` 不构造对应 argv，状态里该组件记为 `disabled`。
- 子进程在独立进程组启动（Windows `CREATE_NEW_PROCESS_GROUP`，POSIX
  `start_new_session=True`），日志追加到 `supervisor/logs/<component>.log`。

### 1.4 崩溃自愈与退避

- 每轮轮询 `proc.poll()`；非 `None` 即视为异常退出（`spawn_failed` 同样按崩溃记）。
- `append_audit("component_exited", exit_code, uptime_seconds, failures,
  backoff_seconds, next_restart_at, error)`。
- `backoff = min(backoff_max, backoff_base * 2 ** (failures - 1))`，默认
  `backoff_base=1.0`、`backoff_max=30.0`。
- 子进程存活时长 `>= healthy_seconds`（默认 60s）后退出时，`failures` 重置为 1。
- 未到 `next_restart_at` 时组件状态为 `backoff`，到点后原地拉起并把 `restarts` +1。

### 1.5 级联优雅退出与单实例

- `run()` 先获取 `wake_daemon.SingleInstanceLock(supervisor.lock)`；失败打印
  `{"schema": "aep-coord-supervisor-v1", "status": "ALREADY_RUNNING", ...}` 并返回
  `EXIT_ALREADY_RUNNING = 3`，不启动任何子进程、不写状态。
- 触发停止的三种方式：`SIGINT`/`SIGTERM`、`stop.json`（`coord-supervisor stop`
  或 `request_stop()`）、测试注入的 `stop_event`/`max_cycles`/`max_seconds`。
- 关闭顺序：逐个子进程 `terminate()` → `wait(grace_seconds)`（默认 5s）→ 超时则
  整棵进程树强杀（Windows `taskkill /PID <pid> /T /F`，POSIX `killpg(SIGKILL)`，
  再回退 `proc.kill()`）；写 `component_stopping` / `component_stopped(forced)` /
  `supervisor_stopped` 审计，清除 `stop.json`，释放锁并恢复信号处理器。

### 1.6 状态聚合（托盘读取）

`status_report(root)` 是纯只读投影：合并 `state.json` 与 `process_identity.alive(pid)`：

```json
{
  "schema": "aep-coord-supervisor-v1",
  "at": "...",
  "coord_root": "...",
  "running": true,
  "supervisor": {"pid": 1234, "status": "running", "pid_alive": true, "cycle": 42, "stop_reason": ""},
  "components": {
    "wake":      {"status": "running", "pid": 1235, "alive": true, "restarts": 0, "failures": 0, "...": "..."},
    "evolution": {"...": "..."},
    "cockpit":   {"...": "..."}
  },
  "cockpit": {"enabled": true, "url": "http://127.0.0.1:8765/", "token": "...", "token_hint": "POST requests need X-Cockpit-Token; the cockpit page embeds it."},
  "audit_tail": [{"schema": "aep-coord-supervisor-audit-v1", "event": "component_started", "...": "..."}]
}
```

`running` 要求 `supervisor.status == "running"` 且记录的 pid 仍存活；`render_status()`
给出无 JSON 工具时的人类可读文本（含 cockpit URL 与 token 提示）。Windows 托盘
脚本直接解析 `coord-supervisor status --json` 即可，无需读日志。

---

## 2. Sub-Agent 裂变契约（`subagent_fanout`）

### 2.1 契约结构

`role_contract.subagent_fanout_spec(required=False, roles=None, min_proof=None)`
生成（schema `aep-subagent-fanout-v1`）：

```json
{
  "schema": "aep-subagent-fanout-v1",
  "required": true,
  "roles": [
    {"id": "implementer", "duty": "main implementation inside the current session"},
    {"id": "verifier", "duty": "boundary cases and regression checks"},
    {"id": "self_critic", "duty": "independent falsification of the claimed result"}
  ],
  "min_proof": {
    "per_role": 1,
    "kinds": ["command_output", "test_result", "file_diff"],
    "note": "each subagent returns at least one reproducible check before the parent submits agent_result"
  },
  "note": "fan out inside your own session sandbox and submit only the converged result to the shared bus"
}
```

- `handoff_brief(..., subagent_fanout=None)`：`None` 时**不写该字段**（保持既有简报
  逐字节兼容）；传 `bool` 或对象时归一化后写入 `brief["subagent_fanout"]`。
- 所有字符串都过 `role_contract._neutral()`：路径与 shell 命令标记直接 `ValueError`，
  简报的中性保证不因新字段被绕过；角色 id / `min_proof.kinds` 只接受
  `[a-z][a-z0-9_-]{0,63}`。
- 语义边界：subagent 是**同一会话沙盒内的临时工作单元**，不持有 AEP 身份，不
  claim、不签 ACK、不对外发消息；主会话复核全部产物并提交唯一收敛的 `agent_result`。

### 2.2 自动开启点（`evolution_loop.py`）

- `CREATIVE_DESTRUCTION`：`_trigger_destruction()` 生成给新候选者的交接简报时固定
  带 `subagent_fanout={"required": True}`，要求接手模型先内部裂变求证再重构。
- 高难度派单：`_issue_challenge()` 发出的 `CATFISH_CHALLENGE` 公告在 `raw_hook`
  里附带 `subagent_fanout`（`required: true`），`coord-watch` 的唤醒结果会原样带上
  `raw_hook`，鲶鱼接手即知需要裂变证伪。

### 2.3 模板与工具

- `cli.natural_join_text()`（`AEP_JOIN.md`）与 `workspace_init --agents-md` 的
  `<!-- AEP JOIN START -->` 块新增 Sub-Agent Fan-Out 规则段；仓库根 `AGENTS.md`
  同步新增一条硬规则并刷新 join 块；根 `AEP_JOIN.md` 用同一生成器重生成。
- `python -m agent_evolution_protocol.federation.handoff_cli brief ... --fanout`
  （`required: false`）与 `--require-fanout`（`required: true`）供只读手工生成带契约的简报。

---

## 3. 跨机只读联邦（`federation_sync.py` + `aep coord-federate`）

### 3.1 只读边界

- **Pull-only**：只读本地文件/共享目录，或对 `http(s)://` 发 `GET`；从不推送、不唤醒
  远端、不调用远端写接口。
- **唯一写路径**：`<COORD>/federation/peers/<peer_name>.json`（临时文件 + `os.replace`
  原子写）与 `<COORD>/federation/pull_receipts.jsonl`（追加 + fsync）；本地核心账本
  （`messages/`、`task_states/`、`claims/`、`approvals/`、事件日志）绝不触碰。
- `peer_name` 归一化为小写并校验 `^[a-z0-9][a-z0-9_.-]{0,63}$`（拒绝 `..`、分隔符、
  纯标点），从根上排除路径穿越。

### 3.2 来源形态与 Schema 门禁

`--source` 支持三种形态：

1. 本地 JSON 文件（`source_kind: "file"`）；
2. 共享目录（`source_kind: "directory"`）：按 `cockpit-state.json` → `state.json` →
   `snapshot.json` → `<peer_name>.json` 顺序找；都没有但目录里恰好只有一个 `*.json`
   时采用它，否则拒绝；
3. `http(s)://` URL（`source_kind: "http"`）：`urllib.request` GET，默认超时 10s，
   大小上限 2 MiB（`Content-Length` 与实读字节双重检查）。

门禁：UTF-8 JSON 对象，`schema == "aep-cockpit-state-v1"`（与
`cockpit_server.STATE_SCHEMA` 一致），且 `liveness`/`feed`/`summary` 为对象、`at`
为非空字符串；任何一项不满足都抛 `FederationError`，**不落盘、不写回执**。

### 3.3 节点记录与回执

写入的 `<peer_name>.json`（schema `aep-federation-peer-v1`）包含：

- `source`、`source_kind`、`source_resolved`、`source_sha256`（原始字节 SHA-256）、
  `fetched_at`、`snapshot_at`、`snapshot_schema`、`read_only: true`；
- `remote`：`coord_root`、`workspace`、瘦身后的 `liveness`（summary + 每个 agent 的
  agent/state/reason/commander/active_claims）、`feed`（counts + 最近 20 条事件）、
  `summary`、`approvals`/`approval_count`/`tasks`/`claims` 计数与 `hold`；
- `verify_receipts`：从远端 feed 中提取的 `agent_result`（或带 `verified` 的）事件回执
  （event_id、at、actor、task、verified、outcome、evidence_count，最多 20 条）；
- `receipt`：同一次拉取的 schema 校验与哈希回执，同时追加到 `pull_receipts.jsonl`。

### 3.4 Cockpit 联邦面板

- `cockpit_server.collect_state()` 新增顶层 `peers`（来自
  `federation_sync.peer_summaries(base)`，只读、容错为空列表）；**不改动** `summary`
  的键集合，既有对 `summary` 的精确断言保持成立。
- 页面新增折叠面板 `<details id="peersPanel">`（「联邦节点（Remote Peers）」），
  卡片展示节点名、`FRESH`/`STALE`（快照超过 6 小时）、`HOLD`、`snapshot_at`、来源
  类型、sha256 前 12 位、在线/额度计数、任务/租约/审批计数、验证回执与逐 agent 状态。
- `aep coord-federate list [--json]` 只读列出所有节点与 `stale`/`age_seconds`。

---

## 4. 测试、棘轮与发版

- 新增测试（80 个用例）：
  - `tests/test_coord_supervisor.py`（18）：argv 构造、单实例锁退出码 3 且不派生进程、
    三组件启动/状态/审计、`--no-cockpit`/`--no-evolution`、spawn 失败记崩溃、
    崩溃退避重启、失败计数升级与健康运行重置、退避封顶、`stop.json` 级联优雅退出、
    忽略 `terminate` 的子进程被强杀、`stop_event`、`status_report` 只读与 pid 存活、
    CLI `status --json`/文本/`stop`。
  - `tests/test_subagent_fanout.py`（27）：字段可选与默认省略、bool/对象归一化、
    角色去重与自定义、`min_proof` 字符串、全字符串中性校验、15 组非法/危险输入拒绝、
    破坏简报 `required=true`、鲶鱼挑战 `raw_hook.subagent_fanout`、
    `natural_join_text`/`workspace_init --agents-md`、`handoff_cli --fanout/--require-fanout`。
  - `tests/test_federation_sync.py`（35）：本地文件/目录/HTTP 拉取、哈希与回执、
    不触碰本地账本、目录候选优先级与歧义拒绝、同节点覆盖与回执累积、HTTP 404/超大拒绝、
    schema 门禁与非法 JSON、`peer_name` 校验、`list_peers` 只读与 STALE 标记、
    `collect_state` 含 `peers` 且 `summary` 不变、页面面板、HTTP `/api/state`、
    CLI `pull`/`list`、manifest 风险声明。
- 棘轮：manifest 从 **137 命令 / 82 有说明 / 55 未记录** 变为
  **139 命令 / 95 有说明 / 44 未记录**（新增 `coord-supervisor`、`coord-federate`
  均带说明；另补齐 `status`、`workspace-init`、`inspect`、`join`、`route`、
  `coord-bootstrap`、`coord-ack-message`、`coord-process-probe`、
  `coord-capabilities`、`coord-session-set`、`coord-wake-status` 共 11 条既有命令说明）。
  `UNDOCUMENTED_CEILING` 55 → 44；吸收文档计数同步；`SKILL.md` 与
  `skill-manifest.json` 重生成（digest `sha256:ad3090a3becc2ce945f3be3e0e9d926eb27e6fa0d50e4aa013d52dd1a77b057f`）。
- 文档：本文件、`WINDOWS_UNATTENDED_GUIDE_20261223.zh-CN.md` 升级为
  `coord-supervisor` 一体化启动流并新增联邦章节；`CHANGELOG.md` 顶部新增 `0.7.24`。
- 版本三处：`pyproject.toml`、`src/agent_evolution_protocol/__init__.py`、
  `tests/test_version_consistency.py` 统一为 `0.7.24`。

## 5. 已知边界

1. **守护只托管三个子进程**：`coord-supervisor` 不托管桌面客户端（Claude Code /
   Codex / Qoder）本身，也不替代 `aep-tray` 的 UI；它只保证三个协调面子进程的
   存活与退出清理。
2. **子进程日志不轮转**：`supervisor/logs/<component>.log` 为追加写，长时间运行需
   外部按需清理。
3. **`stop.json` 是协作式信号**：仅在 supervisor 主循环轮询时被消费（默认 0.5s），
   被强杀的 supervisor 留下的 `stop.json` 会被下一次启动的首轮循环消费并立即退出，
   启动前请先 `status` 确认或删除过期标记。
4. **联邦是快照而非实时流**：`coord-federate pull` 是单次拉取，不轮询、不转发审批；
   远端节点若改了端口或路径需重新拉取。`verify_receipts` 仅从远端 feed 的
   `agent_result` 事件提取，不代表本地重新验证。
5. **`subagent_fanout` 是契约而非强制沙盒**：框架只在简报/公告里声明 `required` 与
   最小证据门槛，实际多开 subagent 仍取决于客户端能力；subagent 产物的复核责任
   始终在主会话。
6. **既存环境失败**：全量测试中 `tests/test_windows_job.py::WindowsJobTests::
   test_contained_test_cannot_request_breakaway` 仍为既存环境限制（与 v0.7.20–v0.7.23
   基线一致）。
