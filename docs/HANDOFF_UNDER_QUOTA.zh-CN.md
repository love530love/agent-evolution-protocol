# 额度受限下的跨厂商指挥权接力（设计说明）

> 适用范围：`federation/command_handoff.py`（指挥权状态机）与
> `coordination/role_contract.py`（分工契约）两个纯逻辑模块的**只读展示层**。
> 本文只描述现有代码能做什么、CLI 怎么调用、以及哪些环节尚未真实落地；
> 不新增 `coord-*` 命令，不改动命令面清单或 `SKILL.md`。

## 1. 为什么需要跨厂商指挥权接力

一场赛事里同时跑着多家厂商的 agent，每家都有独立的额度、积分与时间上限。
如果"当前指挥"恰好是第一个撞到上限的那家，整个协作就会停在原地等它恢复。
因此接力机制必须满足三条硬要求：

1. **跨厂商**：角色名是功能名（`commander` / `scout` / `github` / `builder`），
   不绑定厂商或会话；任何 capable 的 agent 都能接手，弱 agent 也可报名候选。
2. **不猜、不蒙混**：没有证据、非法信号、未知角色、越权接手一律 `ValueError`
   （fail-closed），绝不把"大概可以"当成已授权。
3. **可复核**：每次变更追加一条哈希链接事件，`status` 能校验整条链；id 与
   sequence 由规范化内容推导，不用墙上时钟、不用随机数，相同输入必得相同输出。

## 2. 额度信号 → 状态机 → 接手的完整链路

### 2.1 信号（来自 `federation/diagnosis.py`）

| 信号 | 类别 | `yield_role` 后状态 | 含义 |
| --- | --- | --- | --- |
| `quota_exhausted` | 硬额度 | `YIELDED` | 配额耗尽 |
| `credit_exhausted` | 硬额度 | `YIELDED` | 积分耗尽 |
| `usage_limit` | 硬额度 | `YIELDED` | 用量触顶 |
| `time_limit` | 硬额度 | `YIELDED` | 时间触顶 |
| `credit_warning` | 预警 | `LIMITED` | 积分预警，仍可被接手 |

`YIELDED` 与 `LIMITED` 都属于 `TAKEOVER_STATES`，两者都能被接手；
区分的意义在于让 `status` 看出是"硬撞墙"还是"预警降级"。

### 2.2 状态机（`command_handoff`）

```
STANDBY --claim(agent,capability,evidence)--> ACTIVE
ACTIVE  --yield_role(signal,evidence)------> YIELDED | LIMITED
YIELDED/LIMITED --takeover(evidence)-------> TAKING_OVER -> ACTIVE
```

- `register_role(role, capability)`：扩展角色注册表，同参数重放幂等。
- `claim()`：为 `STANDBY` 角色建立**唯一** `ACTIVE` 持有者；已有持有者直接拒绝。
- `volunteer()`：弱 agent 也能报名；能力串不覆盖必需能力时记录为
  `eligible=False`，永远不能接手。证据必填。
- `yield_role()`：只有当前持有者能触发；硬额度→`YIELDED`，预警→`LIMITED`。
- `takeover()`：仅对 `YIELDED`/`LIMITED`、且是 `eligible` 候选者生效；
  原子写入不可变交接记录，安装**恰好一个**新 `ACTIVE` 持有者；同参数重放幂等。
- `status()`：返回全部角色的持有者、候选、证据链与 `chain_valid` 校验结果。

### 2.3 分工契约（`role_contract`）

- `validate_role()` / `ROLES`：角色定义校验与内置角色表（大赛四角色
  `commander` / `scout` / `github` / `builder`，另有 `qa` / `scribe`）。
- `plan_battle_order()`：把任务映射到角色与候选 agent；额度信号命中的
  agent 被排除；无合格候选时保持 `unassigned` 并给出原因，候选只是建议。
- `handoff_brief()`：生成**中性**接手简报，含职责、必需能力、交接原因、
  首步提示与 `evidence_required`；明确声明"不构成授权、命令或执行凭据"。

### 2.4 端到端顺序（调用方自行编排，CLI 不参与写）

```
诊断出额度信号
  -> yield_role(证据) 让角色进入 YIELDED/LIMITED
  -> handoff_brief(角色, 交出方, 接手方, 原因) 生成可复核简报
  -> 接手方核对简报并确认（真实确认动作由调用方完成）
  -> takeover(证据) 安装唯一新持有者
  -> status 复核事件链与当前持有者
```

## 3. 大赛四角色实战映射表

| 角色 | `command_handoff` 必需能力 token | `role_contract` 声明能力 | `role_contract` 关注的信号 | 接手后第一件事 |
| --- | --- | --- | --- | --- |
| `commander` | `command` | `desktop-ui`, `cli` | `quota_exhausted`, `time_limit` | 确认分工表与在途任务，不碰他人未交接工作 |
| `scout` | `recon` | `research`, `cli` | `credit_exhausted`, `usage_limit` | 读已有情报清单，补缺不重写并注明来源 |
| `github` | `repo_intel` | `git-access`, `cli` | `usage_limit`, `quota_exhausted` | 核对已登记仓库与引用，避免重复抓取 |
| `builder` | `build` | `packaging`, `cli` | `quota_exhausted`, `time_limit` | 确认包版本与回表状态，续做未完成步骤 |

> 注意：两张能力列来自**两个不同词表**，模块各自校验，代码里没有自动映射或
> 桥接。`claim` 只认 `command_handoff` 的 token；`handoff_brief` 只是把
> `role_contract` 的声明原样带进简报。把两边对齐是调用方的责任。

## 4. fail-closed 边界（现有实现保证）

- 证据缺失：所有写操作都要求非空证据，空串 / 空列表 → `ValueError`。
- 非法信号 / 未知角色 / 角色名格式错误 → `ValueError`；不回退到默认值。
- 越权与非法的状态跃迁：`NOT_HOLDER`、`ROLE_BUSY`、`ROLE_NOT_TAKEOVERABLE`、
  `NOT_A_CANDIDATE`、`CAPABILITY_MISMATCH` 一律拒绝。
- 单写者：同一角色最多一个 `ACTIVE` 持有者，杜绝双指挥。
- 状态文件损坏或 schema 不匹配 → `ValueError`，不"重置了事"。
- 简报只接受中性文本：含绝对路径或 shell 命令标记（`powershell`、`&&`、
  `|`、`>`、`$(` 等）直接拒绝。
- `status` 会重算每条事件的 `event_id` / `sha256` 与 `prev_sha256`，链断则
  `chain_valid=False`。
- **CLI 侧只读**：`status` 只读取状态文件；`brief` 是纯函数。两者都不写协作区、
  不启动子进程、不联网、不调模型、不读桌面输入。状态变更只由调用方显式调用
  `command_handoff` 的写函数完成。

## 5. 最小可复算命令（模块入口，不进命令面）

在本仓库根目录执行（与验收命令同一解释器）：

```bash
# 1) 查看指挥权状态（--root 指向协作根目录，默认 coordination）
.tools/agent-runtime/Scripts/python.exe -m agent_evolution_protocol.federation.handoff_cli \
  status --root coordination

# 2) 生成接手简报（参数全为中性文本，拒绝路径与命令）
.tools/agent-runtime/Scripts/python.exe -m agent_evolution_protocol.federation.handoff_cli \
  brief --role commander --from agent-a --to agent-b --reason "quota exhausted"
```

两个子命令都把 JSON 打到 stdout；缺参数或参数含禁用内容时以退出码 2 报错。
同一状态文件与同一组参数得到逐字节一致的输出（不含时间戳、不含随机量）。

## 6. 能力卡（可照做）

### 何时用

某厂商 agent 撞额度、需要让别的 agent 接手某个角色，或操作者想核对当前指挥权归属时。

### 前置条件

- 站在仓库根目录；使用项目自带解释器 `.tools/agent-runtime/Scripts/python.exe`。
- 有可读的协作根目录（默认 `coordination`）；状态文件路径为
  `<root>/command_handoff/state.json`，不存在时 `status` 返回空初始状态。
- 交接原因、双方 agent 名都是不含路径和命令的中性文本。

### 步骤

1. `... handoff_cli status --root coordination` 读出当前持有者与可接手状态。
2. `... handoff_cli brief --role <角色> --from <交出方> --to <接手方> --reason <原因>`
   生成简报，按 `evidence_required` 四项逐条确认。
3. 由调用方（不是本 CLI）显式执行 `yield_role` 与 `takeover` 完成状态变更。
4. 再次 `status`，确认新持有者唯一、`chain_valid=true`。

### 回执判定表

| 观察到的输出 | 判定 | 下一步 |
| --- | --- | --- |
| `chain_valid: true` 且角色 `holder` 唯一 | 可信状态 | 可作为接力依据 |
| `chain_valid: false` | 证据链断裂 | 停止接力，先排查状态文件 |
| `brief` 含 `evidence_required` 与 `note` | 简报结构完整 | 按四项补齐证据 |
| 退出码 2 / `error:` | 参数或状态被拒 | 修正参数，不要绕过校验 |
| `takeover_eligible: false` | 角色不可接手 | 等持有者 `yield_role` 后再试 |

### 失败处置

- 看到 `ValueError` 文案一律视为拒绝，不要靠改状态文件"修好"它。
- 简报被拒时优先检查 `--reason` / `--from` / `--to` 是否带了路径或命令符号。
- 状态文件损坏时不要删除它；交给状态机所有者排查。

### 验收门

```bash
.tools/agent-runtime/Scripts/python.exe -m pytest -q \
  tests/test_handoff_cli.py tests/test_skill_manifest.py tests/test_capability_cards.py
```

必须全绿，且 `docs/coordination/skill-manifest.json` 的 `count` 与 `in_sync`
保持原值；新增能力只通过模块入口暴露，不注册 `coord-*` 命令。

## 7. 尚未真实落地的部分（如实列出）

1. **没有自动额度采集**：信号与证据由调用方传入；没有 watcher、定时器或
   厂商额度 API 对接，CLI 不会检测任何上限。
2. **CLI 不能改状态**：刻意不提供 `claim/volunteer/yield/takeover/register_role`
   子命令；状态变更必须由调用方直接调用 `command_handoff` 的写函数。
3. **简报不是授权**：`handoff_brief` 只是协调文本，`from_agent` / `to_agent`
   是普通字符串，没有身份认证、签名或接收方确认凭据。
4. **能力词表已打通（2026-11-23）**：新增纯逻辑模块
   `federation/capability_bridge.py`，把 `role_contract` 的 `desktop-ui` /
   `research` / `git-access` / `packaging` 映射到 `command_handoff` 的
   `command` / `recon` / `repo_intel` / `build`。`bridge.eligibility(role, declared)`
   返回机器可判定的 `eligible` 与 `reason`，`bridge.map_capabilities(...)` 产出
   可直接传给 `command_handoff.volunteer/claim` 的 `capability` 串；未知 token
   只忽略不猜测，未知角色 fail-closed。`handoff_cli` 仍保持只读，不新增命令面。
   验收：`tests/test_handoff_capability_bridge.py`（含与 `_covers` 语义一致性断言）。
5. **未经赛事端到端演练**：大赛四角色映射是按现有代码语义给出的设计映射，
   尚未在真实赛事中完整跑过一轮跨厂商接力。
6. **状态可见范围有限**：`status` 只反映本地已有状态文件；换成空目录看到的
   是初始状态，不代表真实协作区历史。
7. **命令面未扩展**：没有新增 `coord-*` 命令，`cli.py`、
   `coordination/skill_manifest.py`、`docs/coordination/skill-manifest.json`
   与 `docs/coordination/SKILL.md` 均未改动。
