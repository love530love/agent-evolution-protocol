# agentd：常驻本地服务（任意 agent 的“手和脚”）

- 版本：v0.6.72 起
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
  ├─ GET  /health      -> runtime/*.heartbeat.json
  ├─ GET  /agents      -> session_readiness.report + presence.snapshot
  ├─ GET  /readiness   -> session_readiness + delivery_preflight.preflight
  ├─ GET  /orders/<id> -> commander/inbox/<id>.json
  ├─ POST /dispatch    -> commander_base.submit_order  (只入单)
  └─ POST /tick        -> commander.tick               (唯一发送路径)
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

当前 MVP 已经能做到：任意 agent 用一个 HTTP 请求查询“谁能收”、把任务排进队列、驱动唯一 tick 路径。

还没做的三件事：

1. **常驻看护**：`agentd` 目前是独立前台进程，尚未挂到 `resident_guardian` 的 `WINDOWS_JOB` 看护链下。进程挂了不会自愈。
2. **多目标编排**：一次请求只入一个目标。真正的“八爪鱼”需要：一个请求 → 选多个目标 → 各自入单 → 汇总回读 → 失败降级。这应基于 `candidates` 与 `capability_bridge`，而不是在 `agentd` 里写死。
3. **service-name 授权**：目前按 `target`（agent 名）派工。若要按能力授权，按 `docs/AGENTMESH_PROTOCOL_MAPPING_20261206.zh-CN.md` 的方案，用 `preconditions` 的 `capability:` 前缀，不改 schema。

## 7. 边界声明

- `agentd` 不绕过 `commander.tick`；它不直接调用 UIA/CDP，也不直接写 `attempts`。
- `agentd` 不产生 ACK；ACK 仍来自目标 agent 在原会话的回复。
- 未引入任何第三方 HTTP 框架，只用标准库；不新增运行时依赖。
- 单机 loopback，不做跨机 mesh；跨机需求应参考 agentmesh 的协议映射，而不是把 `agentd` 改成分布式。
