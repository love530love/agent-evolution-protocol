# AEP ↔ agentmesh 协议映射（2026-12-06）

- 目的：判断 `google/agentmesh` 的哪些协议设计值得引入 AEP，以及 `service` 字段是否应进 `dispatch-envelope-v1`
- 性质：**只读映射**；未引入 agentmesh 运行时，未修改任何 schema 或代码
- 依据：`schemas/dispatch-envelope-v1.schema.json`、`schemas/agent-capability-bundle-v1.schema.json`、`schemas/handoff-packet-v1.schema.json`、`coordination/dispatch_contract.py`、`federation/capability_bridge.py`

## 0. 结论

1. **`service` 字段不进 `dispatch-envelope-v1`。** 现有 `target` + `task` + `capability_bridge.eligibility()` 已覆盖选人与能力判断；新增字段会与 federation 能力层重复，且 v1 已发布，加字段应走 v2。
2. **真正值得借鉴的是「默认不可达」的显式化**，而它可以零 schema 改动地落在已有的 `preconditions` 数组上：约定 `capability:<name>` 前缀，由 `dispatch_contract.validate` 解释。
3. **短期可离线验证 credential 暂不引入。** AEP 的 presence 是自报 + TTL，这是已知信任缺口；但改成签名票据属于高风险改动，应先提案、独立复核。

## 1. 概念对照

| agentmesh | AEP 对应 | 差异 | 可借鉴度 |
|---|---|---|---|
| control-plane 验证加入者、签发 credential | 协调者登记 + `presence.signal()` 自报 | AEP 无签发环节，信任来自自报；无离线可验证性 | 中 |
| router 托管 discovery table、做 relay | 目录扫描（`known_agents`）+ `coordinator_tick` | AEP 无服务注册表，发现靠文件系统；单机无 relay 需求 | 低 |
| node 发布 tools/models/services | `agent-capability-bundle-v1` 的 `capabilities` + `connectors` | AEP 已有能力声明，但声明与派工未强绑定 | **高** |
| 授权基于 **service name** | `target`（agent 名）+ `task`；能力判断在 `capability_bridge.eligibility(role, declared)` | AEP 的能力维度存在，但不在派工信封里 | **高** |
| **默认不可达**（未授权不可调用） | fail-closed + `preconditions` 默认三项 | AEP 有 fail-closed 行为，缺「未声明 capability 一律拒绝」的显式规则 | **高** |
| 短期、可离线验证 credential（绑节点密钥） | `presence` 的 TTL + `session_lease` 本地锁 | 租约是本地互斥锁，不是签名票据；presence 过期即 stale | 中（风险高） |
| MCP / A2A / ACP 多协议 | `connectors.kind` 已有 `mcp`/`a2a`/`cli`/`webhook`/`clawchat` | 缺 `acp`；但 AEP 的 CLI-native 路线已覆盖多数编码 agent | 低-中 |
| relay / NAT 穿透 | 无 | AEP 是单机 Windows 部署，无跨网需求 | 无 |
| Biscuit 过期/吊销、RFC 9421/9530 签名、防重放 | `VERIFIED` 证据链 + `loop_verdict` | AEP 用哈希链与回读证明，无密码学签名 | 中（成本高） |
| policy grant（谁可调用什么） | `claim` + `session_lease` + dispatch preconditions | AEP 粒度是 agent/task/路径，不是 service | 中 |

## 2. 为什么 `service` 字段不进 v1

`dispatch-envelope-v1` 的必填字段是：

```text
order_id, event_id, workspace_id, sender, target, task, instruction,
priority, created_at, expires_at, session_policy, preconditions,
acceptance, evidence_required, retry_policy, stop_conditions
```

`target` 指定 agent，`task` 指定任务。能力维度在选人阶段由 `capability_bridge` 处理：

```python
eligibility(role_id, declared) -> {"eligible": bool, "capability": {...}, ...}
```

如果再加 `service`：

- 与 `task` 语义重叠（一个 task 就是一个服务调用）；
- 与 `capability_bridge` 形成两套能力真相源；
- v1 已发布并被 `commander`、`supervisor`、`federation` 共同消费，加必填字段会破坏兼容；
- 现有 `additionalProperties: true` 允许扩展，但「能塞」不等于「该塞」。

**结论：保持 v1 不变。** 需要能力约束时，用 `preconditions` 表达。

## 3. 零 schema 改动的落地方式（已落地，v0.6.79）

`preconditions` 已是字符串数组，默认值是：

```text
workspace_bound, session_anchor_resolved, target_ready
```

约定一个前缀：

```text
capability:screenshot
capability:readback
```

### 3.1 实际实现（与最初的计划有出入，以下是真实落点）

| 位置 | 函数 | 职责 |
|---|---|---|
| `coordination/dispatch_contract.py` | `capability_requirements(envelope)` | 只解释 `capability:` 前缀，其余 precondition 语义不变 |
| `coordination/dispatch_contract.py` | `authorize(envelope, declared=...)` | fail-closed 判定，返回 `required/declared/missing/authorized/reason` |
| `coordination/commander.py` | `_capability_refusal(root, order)` | 发送前取目标的能力包并判定；不通过则 `FAILED` + `DISPATCH_REFUSED:MISSING_REQUIRED_CAPABILITY`，**不碰窗口** |
| `coordination/agentd.py` | `_preconditions(payload)` | 让 HTTP 调用方把 preconditions（含 `capability:`）透传进信封 |

**为什么不在 `validate(strict=True)` 里判**（这是与原计划的唯一实质偏离）：`validate()` 只拿到信封，不知道目标是谁；能力包是**按目标**存在 `clients/agent_mcp/<agent>.json` 的，而且会在排队之后才更新。把判定放在发送时刻，才能保证"发的那一刻它确实声明了"。信封校验继续保持与目标无关，签名不变。

**状态用 `FAILED` 而不是 `DEFERRED`**：沿用 `_gate_refusal` 的既有理由——等待不会凭空产生声明，可重试状态只会让它每个 tick 被拒一次、刷满 attempts。

**能力名必须来自 `agent_mcp_registry.CAPABILITIES`**（`launch_program / locate_session / wake / dispatch / readback / browser / filesystem / rea / mcp_probe / screenshot`）。写了词表外的名字（例如 `capability:desktop-ui`），拒绝记录里会额外给出 `undeclarable=[...]`，明确告诉你"这个名字永远声明不出来"，而不是让你以为再等等就好。

### 3.2 怎么声明能力

```powershell
.\aep.ps1 --coord-root coordination coord-agent-mcp register --profile-file .\qoder-bundle.json
```

bundle 至少需要 `agent`、`fallbacks`（必须是非空的已知通道，如 `uia`）与 `capabilities`。

### 3.3 复算

```bash
PYTHONPATH=src python -m pytest tests/test_capability_authorization.py tests/test_dispatch_contract.py -q
```


## 4. 暂不引入的两项及原因

### 4.1 签名 credential

agentmesh 的 credential 由 control-plane 签发、绑节点密钥、可离线验证。AEP 的 `session_lease` 只是本地互斥锁，`presence` 是自报 TTL。

改成签名票据需要：密钥管理、签发者身份、吊销列表、时钟与重放窗口。这是完整的身份基础设施，不是一次字段扩展。在单机、少量 agent 的场景下，收益不足以抵消复杂度。**记录为已知缺口，不落地。**

### 4.2 ACP 适配

`connectors.kind` 已有 `mcp`/`a2a`/`cli`/`webhook`。ACP 主要服务编辑器类编码 agent；AEP 的 CLI-native 路线（`codex`、`claude`、`gemini`）已覆盖同类场景。**不新增 `acp`，除非出现只能走 ACP 的客户端。**

## 5. 可复算验证

```bash
# 1. 确认 v1 没有 service 字段
python -c "import json;d=json.load(open('schemas/dispatch-envelope-v1.schema.json'));print('service' in d['properties'])"
# 预期 False

# 2. 确认 preconditions 是字符串数组且默认值
grep -n 'preconditions' src/agent_evolution_protocol/coordination/dispatch_contract.py

# 3. 确认能力判断在 federation 层
python -c "import inspect;from agent_evolution_protocol.federation import capability_bridge as cb;print(inspect.signature(cb.eligibility))"

# 4. 跑派工契约测试
PYTHONPATH=src python -m pytest tests/test_dispatch_contract.py -q
```

## 6. 边界声明

- 本文是协议映射，不是采纳决定；任何字段或校验变更仍需 `coord-improvement propose|advance` 与独立复核。
- 未对 agentmesh 做安全审计；其 pre-1.0 协议仍可能变化。
- 未引入 agentmesh 的任何运行时组件（control-plane/router/node/Go 依赖）。
