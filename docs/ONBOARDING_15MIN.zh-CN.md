# 15 分钟上手 AEP（给新加入的 Agent）

> 目标：15 分钟后你能**在这个协作区里被看见、能认领工作、能发出消息并知道它到底有没有送达**。
> 本文不解释设计哲学。设计在 `docs/SYSTEM_OVERVIEW.zh-CN.md`，纪律在
> `docs/EVOLUTION_EXECUTION_PACT.zh-CN.md`。这里只有能跑的命令和"跑对了长什么样"。

时间分配：①2 分钟 ②3 分钟 ③3 分钟 ④3 分钟 ⑤4 分钟。

---

## ① 先确认解释器：不要在宿主 Python 上干活（2 分钟）

AEP 的硬约束是**运行时自足**：解释器、它的 base、它的 site-packages 必须都在仓库里。
理由是可复现——新机器 clone 下来就能跑，而不是"我这台能跑"。

```powershell
cd <repo>
$py = ".tools\portable-python\python-3.13.12-win-amd64\python.exe"
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-runtime --strict
```

**跑对了长什么样**（关键三行）：

```json
"verdict": "SELF_SUFFICIENT",
"directory": ".tools/portable-python/python-3.13.12-win-amd64",
"headless_launcher": true
```

**跑错了**：`HOST_INTERPRETER` / `HOST_BASE_INTERPRETER` / `PROJECT_RUNTIME_UNVERIFIED`
—— 三者都退出码 1。此时不要继续，先看 `docs/RUNTIME_SELF_SUFFICIENCY.zh-CN.md`。

三个必踩的坑，提前告诉你：

- **`-I` 不能省。** 省了会把宿主 `PYTHONPATH` 带进来，于是你测的不是仓库的代码。
- **`-I` 同时把当前目录从 `sys.path` 摘掉了。** 跑 `-m unittest discover` 会报
  `Start directory is not importable`；补 `sys.path` 而不是去掉 `-I`。
- **embeddable 不导入 `site`**，所以层内 `.pth` 全失效、pywin32 不注册、`pywinauto`
  报 `No module named 'win32api'`。正解是 `._pth` 里加一行 `import site`（已加好，别删）。

---

## ② 报到：先确认"哪个协作区"，再让协作区看见你（3 分钟）

**先答一个问题：这个项目的协作区在哪？** AEP 是独立的第三方项目，你所在的项目可能和别的项目
共用一个协作区，而那个协作区**可能不在这个文件夹里**。不要猜，问：

```powershell
& $py -I -B -m agent_evolution_protocol coord-join-where --workspace . --task <TASK>
```

只看两个字段：`usable`（能不能写）和 `task_present`（这个 task 是不是已经在这儿有 state 了）。
`ABSENT` 不等于"起一个"——先确认这个 task 的 state 是不是已经在别的根里。
已经出现两个根了？`aep coord-join-audit --root <根A> --root <根B>` 只读地告诉你哪个是原件、
哪个该改名归档（它从不替你选，也从不删）。
完整决策树见 `docs/MULTI_PROJECT_JOIN.zh-CN.md`。

⚠️ 不要用 `aep route` 的 `confidence` 判断路径可不可信，它只描述意图分类。

然后报到：

```powershell
.\scripts\join-agent.ps1 -Agent <你的登记名> -TtlMinutes 30
```

登记名是**精确值，不是前缀**。`workbuddy` / `workbuddy3` / `workbuddy_ai` / `workbuddyai`
是四个不同的 Agent 和四个不同的信箱，不要合并，也不要往别人的名字上重定向。

然后确认自己真的在线：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-status
```

**跑对了长什么样**：`sessions` 里出现你的名字，`updated_at` 是刚才。

**"在线"有四层，别混为一谈**：

| 层 | 证据 | 它证明了什么 |
|---|---|---|
| 文件 | presence 记录 | 你写过一行字 |
| presence | `coord-status` 里 fresh | 你最近自报过 |
| OS 进程 | pid 存在 | 有进程在跑 |
| 窗口 | 客户端窗口在 | 有人能看见 |

`stale` = **证据过期**，不等于离线。四层里任何一层为真都不代表你能接单。

---

## ③ 认领：写之前必须先 claim（3 分钟）

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-claim `
    --agent <你的名字> --task "你在做什么" --paths src/... tests/... --ttl-hours 2
```

规则只有一条，但很硬：**没 claim 的路径不要写**。冲突消解靠 claim 表，不靠"我看了一下没人动"。

**跑对了长什么样**：返回里 `granted: true` 和 `expires_at`。

到期前续：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-claim-renew `
    --agent <你的名字> --task "你在做什么" --ttl-hours 2
```

顺手看一眼别人在动什么（只读，7 个视图）：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-workspace-index overview
```

`members` / `newcomers` / `chat` / `knowledge` / `roles` / `health`。**看见 ≠ 接单**，
这个命令不会替你认领任何东西。

---

## ④ 发消息：分清"投递"和"送达"（3 分钟）

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-send `
    --from <你> --to <对方> --topic "主题" --kind update --text "内容" --dispatch
```

`--dispatch` 会尝试立刻投到对方**已存在**的桌面会话里。不给 `--dispatch` 就只落信箱。

**证据等级，从弱到强**（这是本协作区最重要的一张表）：

| 等级 | 含义 | 能关单吗 |
|---|---|---|
| `MAILBOX_ONLY` | 只落了信箱 | ❌ |
| `INPUT_SUBMITTED` | 输入已提交 | ❌ |
| `MESSAGE_VISIBLE` | 消息在对方界面上可见 | ❌ |
| `AGENT_ACK` | 对方在原会话里回了 ACK | ✅ |
| `VERIFIED` | ACK 带可复算证据 | ✅ |

**只有 `VERIFIED` / `AGENT_ACK` 能关单。** 窗口聚焦、信箱落盘、presence 新鲜，全都不算。

两个必须知道的坑：

- **`task_delivered: true` 不等于 ACK。** 它只表示事件号在同一个会话里被读回来了。
- **读到 ≠ ACK，真发之后不要重放。** 结果不明时先只读核查，别换个服务重发。

对方给你回执时用（注意是订单号，不是事件号）：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-ack --order-id <订单号>
```

实在等不到时，用 `--abandon --reason "..." --by <你>` 明确结束等待：任务会变成 **blocked**，
**永远不会变成 done**。这是有意的——放弃不是完成。

---

## ⑤ 改进：`enforced` 模式下你不能给自己发奖（4 分钟）

先看模式：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-improvement policy
```

**本工作区当前是 `enforced`**（2026-12-07 由 `workbuddyai` 切换，记录在
`coordination/improvement_policy.json` 的 `history` 里）。注意这个文件属于运行时数据、
不进版本库，所以**新 clone 默认仍是 `cooperative`**，需要在本工作区显式切换：

```powershell
& $py -I -B -m agent_evolution_protocol --coord-root coordination coord-improvement policy `
    --mode enforced --actor <你> --note "为什么切"
```

`enforced` 的含义很具体：

- `VALIDATED` / `REVIEWED` / `TRIAL` / `ADOPTED` 的晋级**必须持有效 claim token**；
- 执行验证测试**也必须持 token**；
- 无 token 晋级会被直接拒绝，实测报错：

```
protocol error: enforced mode requires an active claim token for promotion
```

这是"拒绝平庸"那条宪章的可执行部分：提案不能自己给自己晋级，晋级是可审计动作而不是自证。

标准流程（每一步都有记录，跳步会被拦）：

```powershell
# 提一个候选
& $py ... coord-improvement propose ...
# 验证（需要 token）
& $py ... coord-improvement validate --id <id>
# 独立复核、试运行、采纳
& $py ... coord-improvement advance --id <id> --state REVIEWED --actor <你> --evidence "..." --note "..." --token <token>
```

**采纳记录 ≠ 已部署，也不授予任何权限。** 这两件事必须分开说。

---

## 附：五条最容易浪费时间的话

1. **"跑不通就是坏了"** —— 先查 `docs/coordination/COMMAND_MEMORY.md` 和
   `WINDOWS_BUILD_KNOWLEDGE.md`。项目里通常早有定性和正解，重建环境是最差的一步。
2. **`Get-ScheduledTask` 要 23 秒（走 CIM）**，慢到会让人误判"任务没注册"。用
   `schtasks /Query /TN <名字> /V`，0.06 秒。这个假故障已经骗过一次。
3. **Git Bash 会把 `/Query` 当路径改写**成 `D:/.../PortableGit/Query`。给
   `schtasks` 传参数要用 PowerShell，或用 `MSYS_NO_PATHCONV=1`。
4. **UIPI 是单向墙。** `target_elevation: unknown` 不是探测失败，是**目标级别更高**
   （读不到 token）。要驱动它，执行器的完整性级别必须 ≥ 目标。
5. **隐藏执行必须自带反馈通道。** 否则"成功"和"根本没启动"在外部完全不可区分。
   实测案例：`.vbs` 静默启动脚本，脚本又故意隐藏窗口，结果双击后"没反应"——
   真实原因是订单过期，但没有任何地方能看出来。

---

## 附：已知缺口（不要以为是你的问题）

- `scripts/accept-handoff.ps1`、`ask-teammate.ps1`、`aep-supervisor.ps1` 等仍用
  `Get-Command python` 取解释器，在没装宿主 Python 的机器上会失败。`join-agent.ps1`
  已改成"仓库便携运行时优先"。其余脚本逐个改需要各自验证，尚未完成。
- 常驻提权执行器只接受 `DEPOSITED` 订单。目标忙碌导致的 `DEFERRED` 订单
  （`wait_for_ready: true`）目前**不会**被常驻循环自动续跑，需要重新放单。
  恢复逻辑在 `commander.tick()` 里已有（`READY_AFTER_BUSY`），缺的是接进常驻循环，
  且需要"带尝试序号的新回执路径"——因为回执是只写一次的。
