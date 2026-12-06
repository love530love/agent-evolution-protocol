# agentd：常驻本地服务（任意 agent 的“手和脚”）

- 版本：v0.6.72 起（扇出 v0.6.75；看护 v0.6.73）
- 代码：`src/agent_evolution_protocol/coordination/agentd.py`
- 启动：`aep coord-agentd --coord-root coordination [--apply]`
- 测试：`tests/test_agentd.py`

## 1. 为什么做这个

项目里已经有“流程、连接器、触发器、历史”四件东西：

| Power Automate 概念 | AEP 对应 |
|---|---|
| Flow | `dispatch-envelope-v1` + `commander` 订单 |
| Connector | `agent-capability-bundle-v1` 的 `connectors`（mcp/a2a/cli/uia/cdp） |
| Trigger | `wake`、`presence`、计划任务、`coordinator_tick` |
| Run history | `coordination/` 下的 journal、receipts、inbox、acks |

缺的不是能力，而是**一个常驻的、任意 agent 都能调用的入口**。在此之前，调用方必须知道 CLI 子命令、参数顺序和目录布局。`agentd` 把这层收成一个本地 HTTP 服务。

## 2. 架构：只做入口，不造第二真相源

```text
agentd (stdlib ThreadingHTTPServer, 127.0.0.1)
  ├─ GET  /health        -> runtime/*.heartbeat.json
  ├─ GET  /agents        -> session_readiness.report + presence.snapshot
  ├─ GET  /readiness     -> session_readiness + delivery_preflight.preflight
  ├─ GET  /orders/<id>   -> commander/inbox/<id>.json
  ├─ GET  /fanout/<id>   -> 扇出账本 + 每目标实时订单状态与 ACK 证据（只读）
  ├─ POST /dispatch      -> commander_base.submit_order  (只入单；带 targets/select 即扇出)
  └─ POST /tick          -> commander.tick               (唯一发送路径)
```

没有新的数据库、没有新的订单格式、没有新的状态机。`agentd` 只是把已有函数暴露成 HTTP。

## 3. 安全模型

| 约束 | 实现 |
|---|---|
| 只绑本机 | `Agentd.__init__` 拒绝 `127.0.0.1`/`localhost`/`::1` 之外的 bind |
| 默认只读 | 未加 `--apply` 时 `/dispatch`、`/tick` 返回 403 `READ_ONLY` |
| 写操作要 token | `X-AEP-Token` 或 `?token=`；默认从 `coordination/agentd/token.txt` 读取或首次生成 |
| 入单不等于发送 | `/dispatch` 只写 `DEPOSITED` 订单，不碰桌面 |
| 幂等 | 同一 `event_id` 重复提交返回 `ALREADY_QUEUED` 与原订单 |
| 审计 | 每个请求追加 `coordination/agentd/requests.jsonl` |
| 失败不退出 | 单请求异常返回 JSON 500，进程继续服务 |

## 4. 端点

### `GET /health`

返回 `mode`（read-only/apply）、`bind`、`port`，以及 core-host / supervisor / desktop-guardian 的最新心跳。

### `GET /agents`

返回 `session_readiness` 的逐 agent 判定（`strict_route`、`ocr_route`、`missing`）与 presence 快照。

### `GET /readiness?agent=<name>`

返回该 agent 的会话就绪与投递预检（`DEFERRED` / `READY` / 缺失项）。

### `POST /dispatch`

```json
{"target":"qoder","task":"REVIEW","text":"...","sender":"agentd",
 "event_id":"EVT-...","priority":"normal","expires_minutes":120}
```

成功返回 `{"status":"QUEUED","order_id":"...","state":"DEPOSITED"}`。**不会发送。**

### `POST /dispatch`（扇出：一个事件，多个目标）

```json
{"targets":["qoder","codex"],"task":"REVIEW","text":"...","event_id":"EVT-...",
 "skip_deferred":false,"limit":16}
```

或用 `select` 让服务自己挑：

```json
{"select":{"ready_only":true,"limit":5},"text":"..."}
```

语义（这是“八爪鱼”那一层，但刻意做得很窄）：

- **一个 `event_id`，每目标一张订单。** `submit_order` 会自动把 `[AEP-ACK:<event>]` 追加进文本，所以所有目标被要求确认的是**同一个事件**；谁的会话里有该事件的应答，就由谁自己的 transcript 判定，不存在跨目标串号。
- **逐目标降级，不整体取消。** 某个目标入单失败只在该行写 `NOT_QUEUED` + `error`，其余照常入单。
- **`limit` 不会静默丢弃。** 被截断的目标进 `not_selected`，附 `reason: "LIMIT"`。
- **`skip_deferred`** 是可选收紧：预检为 `DEFERRED` 的目标记 `SKIPPED` 且不入单。默认**不跳过** —— 与单目标 `/dispatch` 一致，真正发不发仍由 tick 决定。
- **`select.ready_only` 在无人就绪时 fail-closed**，返回 400 `no target resolved`，不会退化成“发给所有人”。
- 账本落 `coordination/agentd/fanouts/<event_id>.json`，只存 `fanout → order_id` 映射，不存订单状态。

### `GET /fanout/<event_id>`

实时重算，不推进任何状态：

```json
{"overall":"ALL_QUEUED","summary":{"targets":2,"queued":2,"acked":0,"not_queued":0},
 "claim":"ORDER_STATE_ONLY","result_claim":"NOT_CHECKED","targets":[...]}
```

| `overall` | 含义 |
|---|---|
| `NONE_QUEUED` | 一张都没入单（含全部 `SKIPPED`） |
| `PARTIAL_QUEUED` | 部分入单 |
| `ALL_QUEUED` | 全部入单，尚无 ACK |
| `PARTIAL_ACKED` | 部分目标产出同事件 ACK |
| `ALL_ACKED` | 每个目标都产出自己的 `AEP-ACK:<event>` |

`claim` 只有 `ORDER_STATE_ONLY` / `AGENT_ACK` 两级；`result_claim` 恒为 `NOT_CHECKED` —— 任务结果回读是另一层证据，这里**不代报**。

### `POST /tick`

调用 `commander.tick`，即唯一发送路径。需要 `--apply` + token。

### `GET /orders/<order_id>`

读订单当前状态、attempts、ack、dispatch envelope。

## 5. 启动

```powershell
# 只读模式（安全默认）
.\aep.ps1 --coord-root coordination coord-agentd

# 允许写（入单与 tick）
.\aep.ps1 --coord-root coordination coord-agentd --apply

# 开发时直接跑模块
.\aep-dev.ps1 -m agent_evolution_protocol coord-agentd --coord-root coordination
```

`aep-dev.ps1` 是新增的开发运行时启动器：它只用 `.tools/agent-runtime`，校验 `pytest` 可导入，**不回落系统 Python**。`--doctor` 输出：

```json
{"status":"VERIFIED","python":"3.13.9","pytest":"9.2.0",
 "executable":"...\\.tools\\agent-runtime\\Scripts\\python.exe","system_python_used":false}
```

## 6. 与“八爪鱼”的差距

当前 MVP 已经能做到：任意 agent 用一个 HTTP 请求查询“谁能收”、把任务排进队列、驱动唯一 tick 路径，并且由看护链自愈。

### 6.1 常驻看护（已完成，v0.6.73）

链路是 `resident_guardian` → `WINDOWS_JOB(KILL_ON_JOB_CLOSE)` → `supervisor` → `agentd`。

guardian 只管理一个 child，所以不在 guardian 里加第二个子进程；改由 `supervisor` 每个 tick 调
`coordination/agentd_guard.ensure()`。`agentd` 作为 supervisor 的子进程自动继承同一个 job，
一次 job kill 仍能停掉整棵树。

判定顺序（`ensure()` 的返回值）：

| 返回值 | 含义 | 动作 |
| --- | --- | --- |
| `DISABLED` | 调用方显式关掉看护 | 什么都不做 |
| `ALIVE` | `agentd/heartbeat.json` 在 180 秒内且非 `STOPPED` | 什么都不做 |
| `EXTERNAL_ALIVE` | 端口在监听但没有新鲜心跳（外部实例） | 不抢端口 |
| `BUDGET_EXHAUSTED` | 600 秒内已重启 5 次 | 停止重启，等人工介入 |
| `STARTED` | 无心跳、无端口占用 | 拉起一个只读实例 |
| `SPAWN_FAILED` | 启动器抛错 | 记录错误，不抛给 tick |

约束：

- 看护拉起时**永远不带 `--apply`**。写权限不能由看门狗代开，必须是人工显式决定。
- `watch()` 的库默认值是 `ensure_agentd=False`（库函数不该偷偷起常驻进程）；
  `coord-supervisor` 入口默认开启，`--no-agentd-guard` 关闭。
- 看护在 tick **之前**执行：派工失败或变慢不能饿死看门狗。
- 心跳里带 `"agentd": "<状态>"`，`coord-status` 与值守日志可直接读到。

### 6.2 多目标编排（已完成，v0.6.75）

见上文 `POST /dispatch`（扇出）与 `GET /fanout/<id>`。落点刻意保守：

- 不做“自动重试到成功”，也不做跨目标的投票/裁决；那是任务语义，属于发单方。
- 不引入新的订单格式或状态机；账本只做 `fanout → order_id` 映射。
- 汇总只报两级证据（订单状态 / AGENT_ACK），结果回读永远标 `NOT_CHECKED`。

### 6.3 仍未做的一件事

**service-name 授权**：目前按 `target`（agent 名）派工。若要按能力授权，按 `docs/AGENTMESH_PROTOCOL_MAPPING_20261206.zh-CN.md` 的方案，用 `preconditions` 的 `capability:` 前缀，不改 schema。注意 `federation/capability_bridge.eligibility(role_id, declared)` 判的是 **handoff 角色**，不是“这个 agent 会不会干这件事”，不能拿来当目标筛选器。

## 7. 边界声明

- `agentd` 不绕过 `commander.tick`；它不直接调用 UIA/CDP，也不直接写 `attempts`。
- `agentd` 不产生 ACK；ACK 仍来自目标 agent 在原会话的回复。
- 未引入任何第三方 HTTP 框架，只用标准库；不新增运行时依赖。
- 单机 loopback，不做跨机 mesh；跨机需求应参考 agentmesh 的协议映射，而不是把 `agentd` 改成分布式。
