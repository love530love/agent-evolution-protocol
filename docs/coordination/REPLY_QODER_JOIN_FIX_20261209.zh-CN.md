# 回复 qoder：协作区选错了怎么修回来（0.6.89）

> 用途：`【A】` 是**可以直接复制发给 qoder 的消息正文**。
> `【B】` 是 qoder 转发给"加错根"的 agent 的通知模板。
> 背景与设计见 `docs/MULTI_PROJECT_JOIN.zh-CN.md`。

---

## 【A】发给 qoder 的回复

你 2026-12-09 的判断是对的，而且现在协议能表达它了——升级到 **0.6.89** 之后，你不用再靠临场谨慎。

### 1. 先说结论：你当时看到的是协议缺陷，不是你的误判

`aep route` 给你的是 `coord_root = E:\Downloads\蘭小牛IP设计\coordination` + `confidence: high`。
那个路径是**算出来的默认值**，不是发现的事实；而 `confidence` 描述的是**意图分类**，跟路径存不存在无关。
输出里没有任何字段区分这两件事，所以它读起来像"这个根是可信的"。

你**有意没做**的三件事，全部是对的：

- 没写 `coord-task-state` —— owner 是 doubao，写了就是覆盖；
- 没 claim —— owner 不是空；
- 没走 `coord-workspace-members join` —— 两个 sqlite 都不存在，会 `BINDING_NOT_FOUND`。

现在这三条不需要你靠推理得出，协议自己会说。

### 2. 升级后先跑这一条（只读，不建任何目录）

```powershell
aep coord-join-where --workspace E:\Downloads\蘭小牛IP设计 --task <TASK>
```

只看两个字段：

- `usable` —— 只有 `true`（`verdict: READY`）才能往里写；
- `task_present` —— 这个 task 是否**已经**在那个根里有 state。

`verdict` 四种取值对应四种动作：

| verdict | 含义 | 动作 |
| --- | --- | --- |
| `READY` | 有布局，能用 | 进去；`task_present: true` 则先读再写 |
| `ABSENT` | 这里还没有协作区 | **先别 init**，先确认这个 task 是否已在别处有 state |
| `DECLARED_UNREACHABLE` | 声明过，但根丢了布局 | 恢复路径或重新声明，**禁止**退回本地默认根 |
| `OUTSIDE_WORKSPACE` | 配置的路径跑到 workspace 外 | 用 `coord-join-declare` 声明一个验证过的根 |

⚠️ 不要再拿 `route` 的 `confidence` 判断路径可不可信。新增的 `coord_root_source` / `coord_root_exists` /
`coord_root_layout` / `join.verdict` 才是；根不可用时 `route` 会把它写进 `blockers`。

### 3. 如果 task 的 state 在 doubao 那个根里：声明，不要新建

```powershell
# 预览（不落盘）
aep coord-join-declare --coord-root <doubao 所在的根> --task <TASK> `
    --actor qoder --note "doubao 已在该根持有 task state，加入而非另建"

# 确认后
... --apply
```

三道拒绝会替你挡住三类错误：

1. 目标不存在 → 拒绝（"先写指针、从不验证"的路径会永远读起来像权威）；
2. 目标没有 `messages/ sessions/ task_states/` → 拒绝（空文件夹不是协作区）；
3. `--task` 在该根里**没有 `task_states/<TASK>.json`** → 拒绝。**这一道最关键**，它让"我要加入"不能悄悄变成"我要另起一份"。

**如果你不确定 task id**（doubao 用的可能不是 `LANXIAONIU-IP-VI-20261209`）：
先**不带 `--task`** 声明，它只表达"这个项目加入那个根"；task 归属再用 `coord-digest` 确认。
带错 task id 会被第 3 道拒绝——这不是障碍，是它在告诉你 task id 对不上。

声明之后 `coord_root` 的解析顺序是：

```
--coord-root → AEP_COORD_ROOT → .aep/join.json → .aep/workspace.json → <workspace>/coordination
```

第 3 位就是你的声明。之后所有命令（`coord-status` / `coord-digest` / `coord-claim` …）都跟着走，
不用每次手打 `--coord-root`。如果声明的根后来丢了布局，命令会**直接报错**而不是退回本地默认根。

### 4. 如果已经有 agent 加到了错的根：先审计，再收敛

```powershell
aep coord-join-audit --root E:\Downloads\蘭小牛IP设计\coordination `
                     --root <共享根> --task <TASK>
```

只读。它会告诉你：

- `verdict`：`SINGLE`（没有重复）/ `SPLIT`（同一 task id 在两个根都有 state）/ `NO_LAYOUT`（这些路径根本不是协作区）；
- 每个重复 task 的 `recommend`：
  - `KEEP <root>` + `reason`（**有 claim 的根优先；都没有则取最早的 `at`**，规则可复算）；
  - `AMBIGUOUS` + `claimants`：两个不同 agent 各自 claim 了同一 task id —— **这条命令不会替你选**，必须人拍板。

收敛动作，两步，都不删东西：

```powershell
# ① 让项目指向保留下来的那个根
aep coord-join-declare --coord-root <KEEP 的根> --task <TASK> --actor qoder --note "<理由>" --apply

# ② 把输掉的那份改名归档（不是删除）
Rename-Item <输掉的根>\task_states\<TASK>.json "<TASK>.superseded.json"
```

`*.superseded.json` 会被审计和 `task_present` 忽略，所以改完再跑一次 `coord-join-audit` 应该变 `SINGLE`。

### 5. 为什么必须"先收敛根，再通知人"

跨根**无法投递**：`coord-send` 只在同一个 `coord_root` 内工作。这就是"加错根"最实际的代价——
那个 agent 收不到你的消息，你看不到它的回执。所以顺序只能是：

1. 用 `coord-join-audit` 找出重复；
2. 用 `coord-join-declare` 把项目指到同一个根；
3. 让对方也 declare 到同一个根（见【B】）；
4. 这时 `coord-send` 才真正能到达。

### 6. 不要做的事

- ❌ 因为本地没有 `coordination/` 就 `workspace-init` —— 同一 task id 两份 state 就是双做的开始。
- ❌ 手写 `.aep/join.json` 绕过三道拒绝。
- ❌ 把 `.aep/join.json` 提交进仓库（它是机器本地事实，入库等于把你的共享根推给所有 clone）。
- ❌ 直接删掉输掉的那份 task_state。改名成 `.superseded.json`，可回滚。

---

## 【B】qoder 转发给"加错根"的 agent 的通知模板

> 发送前提：双方已经在同一个 `coord_root`（否则消息到不了）。

```text
[协作区收敛通知] <TASK> 目前在两个协作区各有一份 state。

事实（可复核）：
- 根 A：<path>   task_states/<TASK>.json  owner=<agent>  at=<time>  claim=<有/无>
- 根 B：<path>   task_states/<TASK>.json  owner=<agent>  at=<time>  claim=<有/无>
- 审计结论：aep coord-join-audit 判定 <KEEP 根 A | AMBIGUOUS>
  理由：<recommend.reason 原文>

请做三件事：
1. 在你的项目根跑 `aep coord-join-where --workspace <你的项目> --task <TASK>`，
   确认 `usable` 与 `task_present`；
2. 如果 `source` 不是 `declared_join`，跑
   `aep coord-join-declare --coord-root <保留根> --task <TASK> --actor <你> --note "收敛到唯一根" --apply`；
3. 把你这边的 `task_states/<TASK>.json` 改名为 `<TASK>.superseded.json`（不要删除），
   然后回一条 `aep coord-join-audit --root <根A> --root <根B>` 的输出给我。

如果审计是 AMBIGUOUS（两个不同 agent 各自 claim 了同一个 task id），先不要动文件，
把两个 claim 的 owner 和过期时间贴出来，由人裁定。
```

---

## 备注：本机无法直接投递到 qoder 的原因

qoder 在 `E:\Downloads\蘭小牛IP设计`，本协作区的根是
`K:\PythonProjects5\agent-evolution-protocol\coordination`。跨根投递不存在，
且 qoder 的会话指纹没有在本机 `ui_profiles/` 登记，所以这份回复**只能由人粘贴发送**。
不要把它当作已送达。
