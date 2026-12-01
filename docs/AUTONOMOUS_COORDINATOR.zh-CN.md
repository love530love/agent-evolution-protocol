# 自治协调者（独立协调中枢）v1

- 版本：v0.6.63 起
- 实现：`src/agent_evolution_protocol/coordination/autonomous_coordinator.py`
- CLI：`coord-autonomous`
- 性质：**决策层**，不是第五个调度器、不是新传输、不是模型、不是常驻进程

## 1. 它是什么

项目已有四条各自正确的链：`campaign_tick`（结算/时限）、`mission_pulse`（任务入库）、`coordinator_tick`（唯一派工路径）、`loop_verdict`/`closure_audit`（只读复核）。缺的是它们之间那个“值班人”:每一拍回答四件事——**看到什么、卡在哪、下一步做什么、为什么不做**。

`coord-autonomous` 就是这个值班人。一次调用 = 一次有界循环：

```
sense（只读采集）→ judge（研判）→ decide（决策）→ act（可选单次派工）→ loop（回环复核）
```

## 2. 硬边界（不可协商）

1. **默认只读**：不带 `--apply` 时零写入；真实 dry-run 已验证 `git status` 不变化。
2. **不伪造 ACK**：所有 ACK / VERIFIED 来自既有 receipt 与复核模块；本模块只*读取*它们。
3. **单次派工**：`act` 最多调用一次 `coordinator_tick.tick(apply=True)`；失败记为 failed，**同一拍绝不重发**——它可能已经输入过。
4. **stale ≠ offline**：陈旧在线证据保留席位但阻止派工，不把席位宣布为离线。
5. **不越权**：无模型、无计时器、无守护进程、无子进程、无桌面自动化、无系统任务；时间可注入。
6. **回环靠证据**：`COMPLETE` 只在复核后 `closure.all_closed is True` 时给出，不因“写成功了”而成立。

## 3. 研判规则

`judge()` 是纯函数。出现任一 blocker 即 `HOLD`：

| blocker | 含义 |
|---|---|
| `NO_FRESH_PRESENCE` | 无新鲜在线证据；陈旧席位不算 |
| `NO_DEPOSITED_ORDER` | 没有可派工的已入库订单 |
| `LOOP_VERDICT_UNAVAILABLE` | 某交接环无法复核 |
| `CLOSURE_AUDIT_UNAVAILABLE` | 三层闭环审计不可用 |
| `UNVERIFIED_HANDOFF_LOOP` | 存在未通过的交接环 |

`decide()` 只有三个动作：`hold`（被阻塞）、`report_only`（默认/未授权）、`dispatch_once`（`--apply` 且 `READY`）。

## 4. 使用方法

```powershell
# 只读研判（默认，安全，可在任何时刻运行）
python -m agent_evolution_protocol coord-autonomous

# 指定证据源
python -m agent_evolution_protocol --coord-root .\coordination `
  coord-autonomous --bridge-root .\coordination --workspace W-xxx --agents codex,qoder

# 唯一写路径：只在研判为 READY 时才会调用既有派工一次
python -m agent_evolution_protocol coord-autonomous --apply
```

输出是 JSON 审计记录：每段落明确“读了什么、得出什么、什么源不可用”。

## 5. 实测证据（2026-12-01，真实 coordination 目录）

```json
"judge": {
  "status": "HOLD",
  "blockers": ["NO_FRESH_PRESENCE", "NO_DEPOSITED_ORDER", "UNVERIFIED_HANDOFF_LOOP"],
  "progress": {"fresh_online_agents": 0, "stale_seats_retained": 20,
               "deposited_orders": 0, "acked_orders": 2,
               "verified_loops": 0, "unverified_loops": 3,
               "closure_all_closed": false}
},
"decide": {"action": "hold", "will_write": false},
"act": {"status": "skipped", "dispatch_path": "none"},
"loop": {"verdict": "NOT_COMPLETE", "writes_performed": 0}
```

解读：**系统当前没有可真发的条件**。20 个 stale 席位被保留但没有一个新鲜；3 个交接环都未验证；因此不派工、不写、不关单。这不是失败，是 fail-closed 生效。

## 6. 测试

`tests/test_autonomous_coordinator.py`：15 项，覆盖只读零写入、事件有界、stale 保留、blockers、决策三态、单次派工、失败不重放、闭环需复核、无自造 ACK。

## 7. 与“完全代替人工”的关系

这一版把**居中协调与按进度研判**落成了可审计的一拍，但**不宣称**已经代替人工：

- 真实 UI 操作与会话定位仍由 `commander`/`uia3`/`send_action_recipe` 承担，它们仍是稳健兜底与可靠能力来源；
- 没有新鲜在线证据时，自治层只会 HOLD，不会用“看起来在线”硬发；
- 没有对方 ACK 与三层闭环时，只会 NOT_COMPLETE，不会自行宣布交付完成。

换句话说：它先做到“**不会骗你的值班人**”，再逐步做到“能替你跑完的值班人”。
