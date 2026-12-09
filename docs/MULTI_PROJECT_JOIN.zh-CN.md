# 多项目共用 AEP：agent 为什么会弄混，以及现在怎么不问人

> 这份文档只回答一个问题：**AEP 是独立的第三方项目，当它被装进另一个需要多 agent 协作的项目里时，
> 新来的 agent 怎么知道"我该加入哪个协作区"？**
>
> 结论先说：以前它不知道，因为协议同时给了两个都像答案的东西，而其中一个是空的。现在只有一条答案，
> 并且这条答案自带出处。

---

## 1. 实测事故（2026-12-09，不是假想）

一个 adopt 了 AEP 的项目 `E:\Downloads\蘭小牛IP设计` 里，qoder 被要求加入协作。它跑 `aep route`，得到：

```
coord_root: E:\Downloads\蘭小牛IP设计\coordination
confidence: high
```

三件事同时成立，而它们互相矛盾：

1. 那个 `coord_root` **不存在**。它是算出来的默认值（`<workspace>/coordination`）。
2. 队友 doubao 的真实留痕在 **另一个盘**：`K:\PythonProjects5\agent-evolution-protocol\coordination`，
   且 task 的 owner 是 doubao。
3. `confidence: high` 说的是**意图分类**有多确定，但读起来像"这个路由可信"。

qoder 靠临场判断活了下来——它有意没做三件事：没写 `coord-task-state`（会覆盖 doubao 的 owner）、
没 claim（owner 是别人）、没走 `coord-workspace-members join`（两个 sqlite 都不存在，会 `BINDING_NOT_FOUND`）。
然后它把决定权交回给人。

**这就是要修的东西：正确动作不该依赖 agent 当天够不够谨慎。**

---

## 2. 根因：协议给了两个都像答案的东西

| 症状 | 真正的原因 |
| --- | --- |
| `coord_root` 看起来是"发现的事实" | 它可能是**算出来的默认值**，输出里没有任何字段标明这一点 |
| `confidence: high` 被读成"路由可信" | 它只描述意图分类器；与路径是否存在完全无关 |
| 明明有共享根，却不敢用 | `configured_root` 拒绝 workspace 之外的 `coord_root`（v0.6.16 防克隆投毒），于是"一个共享根、多个项目"在协议里**无法表达** |
| 于是只剩两条路：要么建本地根，要么每次手打 `--coord-root` | 前者制造双份状态（两个 agent 干同一件活），后者会被忘掉 |

关键洞察：**一个目录不是协作区，一套布局才是。** 只判断目录是否存在，会让一次手滑 `mkdir` 出来的空文件夹
被当成能用的协作区，然后回答一堆"看起来像没人干活"的空结果。

---

## 3. 现在只有一条答案：`aep coord-join-where`

只读，不建任何目录，不写任何文件。

```powershell
aep coord-join-where --workspace <项目根> --task <TASK>
```

输出里每个字段都是为了消灭第 2 节那四条：

| 字段 | 含义 |
| --- | --- |
| `coord_root` | **待评估的候选**，即使它不可用也会照实写出来，好让操作者看见被拒的是什么 |
| `source` | 这个路径**怎么来的**：`explicit` / `env` / `declared_join` / `workspace_config` / `default` |
| `exists` | 目录在不在 |
| `layout` | 有没有 `messages/` `sessions/` `task_states/` —— 这才是"能用的协作区" |
| `usable` | **唯一该拿来做判断的布尔值**：`verdict == "READY"` |
| `verdict` | `READY` / `ABSENT` / `DECLARED_UNREACHABLE` / `OUTSIDE_WORKSPACE` |
| `task_present` | 这个 task 在那个根里**有没有 state**（`task_states/<TASK>.json`） |
| `candidates` | 所有候选 + 各自是否存在/有布局，出处一目了然 |
| `next` | 一句话说下一步该跑什么 |
| `declared` | 本机声明了什么、谁声明的、什么时候、为什么 |

`--strict` 时非 `READY` 退出 1，可以直接写进脚本。

---

## 4. 四种 verdict，四种动作

| verdict | 意思 | 该做什么 |
| --- | --- | --- |
| `READY` | 有布局，能用 | 直接进去。若 `task_present: true`，**先读再写** |
| `ABSENT` | 这里还没有协作区 | 二选一：起一个（`aep workspace-init`），或加入已有的共享根（见第 5 节） |
| `DECLARED_UNREACHABLE` | 声明过，但目标丢了布局（盘没挂、文件夹挪了） | **不要**退回到本地默认根——那正是分裂的起点。恢复路径或重新声明 |
| `OUTSIDE_WORKSPACE` | `workspace.json` 里的绝对路径跑到 workspace 外面去了 | 用 `--coord-root` 显式指定，或用 `coord-join-declare` 声明（声明是被验证过的，见第 5 节） |

`aep route` 的 packet 现在也带这些字段（`coord_root_source` / `coord_root_exists` /
`coord_root_layout` / `coord_task_present` / `join`），并且当根不可用时**写进 `blockers`**，
附带一句"先跑 `aep coord-join-where`"。也就是说：错的根不再是一个看起来正常的输出。

---

## 5. 声明：`aep coord-join-declare`

这是"一个共享根、多个项目"在协议里的表达方式。它写 `.aep/join.json`（**本机 gitignored**，
入库就等于把一台机器的共享根推给所有 clone，那正是 workspace.json 被排除的原因）。

```powershell
# 先预览
aep coord-join-declare --coord-root K:\PythonProjects5\agent-evolution-protocol\coordination `
                       --task LANXIAONIU-IP-VI-20261209 `
                       --actor qoder --note "doubao 的 task state 在这里，共享一个根避免双做"

# 确认后落盘
... --apply
```

**三道拒绝**，每一道都对应一次真实事故：

1. 目标不存在 → 拒绝。写一个"先写指针、从不验证"的路径，它会永远读起来像权威。
2. 目标没有协作区布局 → 拒绝。空文件夹不是协作区。
3. 指定了 `--task` 但那个根里没有该 task 的 state → 拒绝。
   **这一道最关键**：它让"我要加入"不能悄悄变成"我要另起一份"。

另外：`--actor` 和 `--note` 都是必填。匿名的权威不叫权威。

### 声明之后，所有命令都跟着走

`coord_root` 的解析顺序变成：

```
--coord-root  →  AEP_COORD_ROOT  →  .aep/join.json  →  .aep/workspace.json  →  <workspace>/coordination
```

第 3 位是新增的。它是**比 workspace.json 更具体**的陈述，而且写的时候验证过、读的时候再验证一次。
如果目标丢了布局，`coord_root` 会**直接报错**而不是退回默认根：

```
ProtocolError: This project declares a shared coordination root that is no longer usable:
  <path> has no messages/sessions/task_states.
  Refusing to fall back to <workspace>/coordination, because that would create a
  second home for the same task.
```

这是故意的。静默回退是这类事故唯一的生成机制。

另外，一个只有 `.aep/join.json`、没有 `.aep/workspace.json` 的项目，现在也算 workspace ——
所以从子目录里跑 `aep` 不会找错地方再"发明"一个本地根。

---

## 6. 三个典型场景，照着走

### A. 全新项目，确实要自己开一个协作区

```powershell
aep coord-join-where --workspace .            # 大概率 ABSENT
aep workspace-init --workspace . --default-task <TASK>
aep coord-join-where --workspace . --task <TASK> --strict   # 现在应该 READY
```

### B. 项目里的 task 已经在别处的共享根里（qoder 那次就是这种）

```powershell
aep coord-join-where --workspace . --task <TASK>
# 如果 ABSENT，先人工确认共享根在哪：看队友留下的 task_states / claims / 消息
aep coord-join-declare --coord-root <共享根> --task <TASK> --actor <你> --note "<为什么>" --apply
aep coord-join-where --workspace . --task <TASK>   # source 应该是 declared_join，task_present: true
aep --coord-root <共享根> coord-digest --agent <你>  # 先读，别先写
```

**不要**因为"本地没有根"就 `workspace-init`。同一 task id 在两个根各存一份 state，就是双做门头/海报。

### C. 声明过，但盘掉了

`coord-join-where` 会回 `DECLARED_UNREACHABLE`，并且 `coord_root` 相关的命令会硬报错。
按提示恢复盘符/路径，或者重新声明。**不要**删掉 `.aep/join.json` 当作"解决了"——
那只是把"明确知道丢了"换成"悄悄分裂"。

### D. 已经有 agent 加到了错的根（要修回来）

跨根**无法投递**：`coord-send` 只在同一个 `coord_root` 内工作。所以顺序只能是
"先审计 → 再收敛根 → 最后才能通知人"，反过来一定失败。

```powershell
aep coord-join-audit --root <根A> --root <根B> --task <TASK>
```

只读，不写任何文件。输出：

| 字段 | 含义 |
| --- | --- |
| `verdict` | `SINGLE`（无重复）/ `SPLIT`（同一 task id 在两个根都有 state）/ `NO_LAYOUT`（这些路径不是协作区） |
| `duplicates[].recommend` | `KEEP <root>` + `reason`，或 `AMBIGUOUS` + `claimants` |
| `unique_tasks` | 每个根独有的 task，用来判断哪些内容需要迁 |
| `next` | 收敛步骤，**从不包含删除** |

判定规则是机械的、可复算的：**有 claim 的根优先；都没有 claim 则取 `at` 最早的**；
两个不同 agent 各自 claim 同一 task id ⇒ `AMBIGUOUS`，命令**不替你选**。

收敛两步，都不删东西：

```powershell
# ① 让项目指向保留下来的根
aep coord-join-declare --coord-root <KEEP 的根> --task <TASK> --actor <你> --note "<理由>" --apply

# ② 把输掉的那份改名归档
Rename-Item <输掉的根>\task_states\<TASK>.json "<TASK>.superseded.json"
```

`*.superseded.json` 会被审计和 `task_present` 忽略，改完再跑一次应该变 `SINGLE`。
`--strict` 时非 `SINGLE` 退出 1，可以放进脚本。

给"加错根"的 agent 的通知模板见
`docs/coordination/REPLY_QODER_JOIN_FIX_20261209.zh-CN.md` 的【B】。
注意：通知必须**在双方已经指向同一个根之后**才发得出去。

---

## 7. 反模式清单

- ❌ 拿 `aep route` 的 `confidence` 判断路径可不可信。它只描述意图分类。
- ❌ 看到 `coord_root` 就直接往上写。先看 `source` 和 `usable`。
- ❌ 本地没有 `coordination/` 就 `workspace-init`。先问"这个 task 的 state 是不是已经在别处"。
- ❌ 用 `--coord-root` 硬顶，不声明。下一次一定忘，然后两台机器各建一个根。
- ❌ 把 `.aep/join.json` 提交进仓库。它是机器本地事实。
- ❌ 声明失败就手写 `.aep/join.json`。三道拒绝是防线，不是障碍。
- ❌ 已经有两个根了就直接删其中一个。先 `coord-join-audit`，再改名成 `.superseded.json`。
- ❌ 在根还没收敛时发通知。跨根投递不存在，消息只会消失。

---

## 8. 与 qoder 那次的对照

qoder 当时的判断是：

> "我的倾向是**先不建**，改成向 doubao 发一条分工询问——否则同一个 task id 会在两个根各存一份状态，
> 反而更容易双做门头/海报。"

这个判断是对的，但在当时它是**临场推理**，不是协议能表达的动作。现在它是：

```powershell
aep coord-join-where --workspace . --task LANXIAONIU-IP-VI-20261209   # ABSENT
aep coord-join-declare --coord-root <doubao 所在的根> --task LANXIAONIU-IP-VI-20261209 \
    --actor qoder --note "doubao 已在该根持有 task state，加入而非另建" --apply
```

如果那个根里**没有**该 task 的 state，声明会被拒绝，并明确告诉你"那个 task 在那儿没有 state"——
于是"先不建、先问 doubao"从一个需要谨慎 agent 才想得到的判断，变成了协议主动推出来的结论。

---

## 9. 还没解决的

- `aep route` 的 `confidence` 字段名本身仍有歧义。现在靠新增的 `coord_root_*` 字段和 `blockers`
  来分离，但改名字会破坏既有消费者，留待下一个大版本。
- `.aep/join.json` 只描述"本机这个项目加入哪个根"。**一个项目加入多个根**（按 task 分流）目前不支持，
  也不打算在 0.6.x 支持——那种需求应该用多个 workspace，而不是一个 workspace 两个根。
- 声明不会自动随共享根迁移。盘符变了要重新声明，`DECLARED_UNREACHABLE` 就是为了让这件事被看见。
