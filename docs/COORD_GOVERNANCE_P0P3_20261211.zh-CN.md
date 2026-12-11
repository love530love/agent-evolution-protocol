# 多 Agent 并发的四条治理：递归守卫、失败冷却、进程普查、ACP 探针

- 版本：v0.6.92（P0–P3 全部落地）
- 日期：2026-12-11
- 前置：`docs/SYSTEM_OVERVIEW.zh-CN.md`、`docs/coordination/COMMAND_MEMORY.md`

---

## 1. 起点：一个未经证实的假设

提出"多 agent 并发拉起进程导致系统卡顿"时，这个判断是**推理**，不是**测量**。先测。

本机实测（2026-12-11，754 个进程）：

| 指标 | 实测值 |
|---|---|
| 逻辑核 | 24 |
| 物理内存 | 127.3 GB，已用 44% |
| 瞬时 CPU 占用 | **10.55%** |
| CPU 累计 Top 1 | `WorkBuddy-app` 75,132 s |
| CPU 累计 Top 2 | `MSPCManagerCore` 37,800 s |
| python 全家（16 个进程） | 合计 **160.9 s** |

结论：**"多 agent 拉起进程导致持续卡顿"在当前负载下不成立**。累计 CPU 前三名全是客户端本体（Electron 外壳、安全软件、ArmySocketServer），不是 AEP 派出去的活儿。

但这不是"没问题"，而是**问题被问错了**。真正的卡顿发生在**并发爆发的那一瞬间**——几十个进程同时创建，杀软逐个扫描，磁盘 I/O 出现尖峰。等它跑完，尸体反而安静。所以"跑完之后的孤儿"和"爆发瞬间的争抢"是两件事，被一句话说成了一件事。

拆开是四件事，对应 P0–P3：

| 编号 | 真实问题 | 失败表现 | 落地 |
|---|---|---|---|
| P0 | 递归派工：agent 派 agent 派 agent | 指数级进程、互相等死 | `dispatch_depth` |
| P1 | 对同一目标的连续失败重试 | 往一个已死的窗口连发十次 | `target_cooldown` |
| P2 | 孤儿进程无法归因 | "这 700 个进程哪个是我的" | `process_census` |
| P3 | 一切投递都要经过窗口 | UIPI 挡住就全停 | `acp_probe` |

---

## 2. 八爪鱼的启示：中央不该管那么多

"像八爪鱼一样的居中协调"这个比喻容易被读成"要一个全知全能的调度器"。章鱼的解剖学恰好相反：约 5 亿神经元，**三分之二长在腕上**，中央只负责身份和生死。

所以 AEP 不做一个管住所有进程的中央，而是**让每个进程自己带上可被验证的身份，中央只做判定**。这正是 P2 的形态：不在中央维护一张"我派了谁"的表（那张表一定会过期），而是让进程的命令行里带着自己的出身。

---

## 3. P0：递归守卫

### 3.1 为什么不能靠环境变量

最自然的做法是设一个 `AEP_DISPATCH_DEPTH` 环境变量，每层 +1。它有两个致命缺陷：

1. **GUI 会话不继承环境。** agent 是桌面客户端里的聊天窗口，不是子进程。它拿到的环境是客户端启动时的环境，不是派工方的。
2. **环境可以自报。** 任何进程都能把它改成 0。

⇒ 深度必须**从账本推导**，不能自报。

### 3.2 实现

`coordination/dispatch_depth.py`：

- 深度 = 从 `human` 起，沿订单账本的 `sender` 链往回的跳数。
- 没有 `dispatch_depth` 字段的旧订单**仍算 1 跳**，不能读成"深度 0 随便派"。
- 默认上限 2，硬顶 8。`_non_negative()` 拒绝 bool 与垃圾输入。
- 扁平扇出不是链：一个 sender 同时发 4 个 target，4 个都是深度 1。

守卫挂在两处：

- `commander_base.submit_order`：写入前拒绝，并给 `payload["dispatch_depth"]` 赋值。
- `dispatch_gate` 第 5 道校验：兜住手改订单。

```
$ aep coord-dispatch-depth --agent workbuddyai
{ "allowed": true, "depth": 0, "limit": 2, ... }
```

32 个测试 + 174 个既有派工测试全绿。

---

## 4. P1：失败冷却

### 4.1 判据只认 FAILED

`target_cooldown.py` 只数 `FAILED`。`DEFERRED` 是"还没"，不是"坏了"——把没送出去算成失败，会让一个忙碌的 agent 被冷却，而这正是它不该被冷却的时候。

参数：2 次失败起冷却，120 秒起，指数退避，上限 900 秒，窗口 1800 秒。

### 4.2 刻意不挡人工派工

冷却只拦**自动调度**（`commander.tick()`）。人明确要发的时候，系统没有资格替人拒绝——它只能记下证据。

```
$ aep coord-target-cooldown --agent qoder
{ "active": false, "failures": 0, ... }
```

15 个测试 + 147 个回归全绿。

---

## 5. P2：进程普查与 argv 身份证

### 5.1 核心纪律

> **Absence of evidence is not evidence of an orphan.**
> （没有证据不等于证据表明它是孤儿。）

杀错别人的进程不可恢复，留一个孤儿可恢复。这个不对称决定了文件里的每一个判断。

所以 `process_census.py` **没有 kill 动词**。`action` 恒为 `"report"`。输出是每个进程一个判定，而 `REAP_CANDIDATE` 必须**同时**满足：

1. 命令行上有 `--aep-owner=<agent>:<task>:<nonce>` 戳；
2. 租约库**被查过**，并且答案是"过期或不存在"。

租约库不存在时，所有带戳进程报 `ATTRIBUTED_NO_LEASE`——"知道是我们的，但不知道它该不该还活着"。这个区别重要，因为据此行动不可逆。

### 5.2 六种判定

| 判定 | 含义 |
|---|---|
| `KEEP` | 带戳 + 租约有效 |
| `REAP_CANDIDATE` | 带戳 + 租约库查过且为负 |
| `ATTRIBUTED_NO_LEASE` | 带戳，但活性不可判定（无租约库 / 租约不可读） |
| `REDUNDANT_SUSPECT` | 客户端程序有**多棵独立进程树** |
| `UNATTRIBUTED` | 解释器无戳：可能是我们的，也可能是任何人的 |
| `FOREIGN` | 无 AEP 证据，不归我们判断 |

进程名不是证据：`python.exe` 既是本项目跑的，也是这台机器上一百个别的工具跑的。

### 5.3 `REDUNDANT_SUSPECT` 的第一版是错的

第一版按"同名进程数 > 1"判定，实测产出 **171 个**冗余嫌疑——几乎全是 Chrome / Edge 的子进程。Chrome 按设计要跑三十个 `chrome.exe`，把这种叫冗余，等于把唯一一个真重复埋在一百个假的下面。

改为**只数独立进程树**（父进程不是同名 exe 的才算一棵树），并把 `msedgewebview2` 这类被多个宿主内嵌的运行时排除。171 → **41 → 0**。

### 5.4 谁续租约，决定了孤儿能不能被发现

租约必须由**父进程**续写，不能由子进程自报。

如果子进程自己续租，它永远不会变成孤儿——它当然觉得自己活着。而孤儿的定义恰恰是"**没人认领了但还活着**"。所以：`resident_guardian` 每次 tick 续写，`agentd_guard.ensure()` 每次调用续写，一旦父进程停了，带戳的子进程就会在租约到期后变成 `REAP_CANDIDATE`。

续写是半衰期的：剩余 TTL 低于一半才重写，所以常驻进程每 5 秒 tick 一次，磁盘只每 ~7 分钟写一次。

### 5.5 戳打在哪里，以及为什么不能打在所有地方

戳是追加到 argv 的，所以**只能在 AEP 拥有完整 argv 的地方打**：

| spawn 点 | 打戳 | 理由 |
|---|---|---|
| `resident_guardian` → `supervisor` | ✅ | argv 全由 AEP 构造 |
| `agentd_guard` → `agentd` | ✅ | 同上 |
| `desktop_providers` → 探测 worker | ✅ | 同上，且有租约、finally 释放 |
| `external_runner` / `external_job_worker` 的**目标命令** | ❌ | argv 是用户的：`git status --aep-owner=...` 不是 git 命令 |
| `acp_probe` 的子进程 | ❌ | argv 是第三方程序的：给 `qoder --acp` 加未知参数会让它退出 |

用户命令由 Windows Job 对象兜住（`KILL_ON_JOB_CLOSE`），普查对它们如实报 `UNATTRIBUTED`，不假装知道。

配套改动：`supervisor`、`agentd`、`desktop_mcp_worker` 的 argparse 都注册了 `--aep-owner`（`help=SUPPRESS`）。**不加这一步，戳就是未知参数，argparse 会以退出码 2 杀掉自己的进程**——一个会杀死自己进程的戳比没有戳更糟。

### 5.6 实测

普查 784 个进程，**66–70 ms**（目标 100 ms）：

```
scanned 784, totals {"FOREIGN": 692, "UNATTRIBUTED": 22, "REDUNDANT_SUSPECT": 70}
attributed 0, reap_candidates []
```

`attributed: 0` 是**正确的诊断结果**：改动前没有任何进程带戳，所以一个都证明不了是自己的。而这恰好暴露了 5 个 `pythonw.exe` 里哪 4 个是本项目的、哪 1 个不是：

```
55172  ...pythonw.exe -m agent_evolution_protocol.coordination.supervisor    ← AEP 的
85604  ...pythonw.exe -m agent_evolution_protocol.coordination.agentd        ← AEP 的
18232  ...pythonw.exe  <AEP 脚本>                                            ← AEP 的
37736  ...pythonw.exe  <AEP 脚本>                                            ← AEP 的
60616  D:\A\envs\py312\pythonw.exe ...Win_ComfyUI\user\boundary_probe.py     ← 不是
```

改动前的普查**一条也证明不了**。这就是"身份证必须先于收割器"的实证。

带戳进程的真实闭环（起一个真进程验证）：

| 状态 | 普查结果 |
|---|---|
| 带戳 + 租约 LIVE | `attributed: 1`，`KEEP` |
| 租约被释放 | `REAP_CANDIDATE`，理由 `absent` |
| 租约到期 | `REAP_CANDIDATE` |

60 个测试。

---

## 6. P3：ACP 探针

### 6.1 为什么这是最值得做的一条

AEP 现有的每一条投递通道都要经过窗口：UIA 打字，OCR 读回。这条路的代价是——锁屏不能发、最小化不能发、目标提权就全停（UIPI 硬墙）。整个系统的可用性被绑在"窗口是不是开着且不比我高"上。

ACP（Agent Client Protocol）是 JSON-RPC over 子进程 stdin/stdout：**没有窗口，没有焦点，没有 OCR，没有 UIPI**。它能不能用，是个经验问题，所以探针只回答这个问题，绝不据此行动。

### 6.2 协议事实（来自官方规范，非推测）

- 传输：stdio，UTF-8，**换行分隔，单条消息内不得有换行**。
- `initialize`：必须带 `protocolVersion`（当前为 `1`）与 `clientCapabilities`；agent 必须回 `protocolVersion` + `agentCapabilities`。
- `session/new`：必须带 `cwd`（绝对路径）与 `mcpServers`（数组）；agent 必须回唯一 `sessionId`。

### 6.3 三条纪律

1. **握手不是投递。** 探针**从不**发 `session/prompt`。发一条就是"凭一次探测的结果对别人的会话采取外部动作"，而这正是 `delivery_preflight` 存在的理由。结果里硬编码 `"delivery": false`。
2. **不给自己加权限。** `clientCapabilities` 里 `fs.readTextFile` / `fs.writeTextFile` / `terminal` 全部声明为 `false`。一个主动索要文件系统和终端访问的探针，是在请陌生人开车。
3. **不静默。** agent 反过来发 `session/request_permission` 时，探针回 `{"outcome": "cancelled"}`——协议自己的"没人应答"取值。忽略它，在对面看来和客户端卡死一模一样。

### 6.4 实测：本机存在真实 ACP agent

`opencode acp` 的 `--help` 写着 `Start an Agent Client Protocol server`。实测握手：

```json
{
  "status": "READY",
  "agent_info": { "name": "OpenCode", "version": "2.3.0" },
  "protocol_version_answered": 1,
  "session_opened": true,
  "session_id_present": true,
  "elapsed_seconds": 6.457,
  "child_stopped": true,
  "delivery": false,
  "note": "A handshake is not a delivery. No prompt was sent; the session, if any, was abandoned unread."
}
```

事后核查：无残留 opencode 进程，工作目录无新文件。

本机其余候选 `qoder`、`codex`、`claude` 的 `--help` 均未出现 acp 字样（**未声明不等于不支持**，但本次未逐个盲试——盲试会把"未知参数"和"协议不支持"混为一谈）。

进一步核对了它们的子命令面：`qoder` 是 VS Code 派生（Electron 外壳，只有 `--diff/--merge/--goto` 这类编辑器参数），`codex` 有 `app-server`/`exec-server`/`mcp` 但无 `acp`，`claude` 有 `agents`/`attach`/`gateway`/`mcp` 但无 `acp`。**结论：本机已安装的四个 CLI 里只有 OpenCode 一个实现 ACP。** 这条证据很重要，它推翻了"ACP 立刻能解 UIPI"的乐观读法——ACP 是未来 agent 的通道，不是现存这四个的通道。

28 个测试，全部对**真实子进程**跑，覆盖：合规、版本不匹配、JSON-RPC 错误、静默超时、stdout 打横幅、`session/new` 无 id、中途索要权限、仅 initialize、可执行文件不存在、子进程确认停止。

### 6.5 投递：第一次无窗口的真实往返

`handshake` 只回答"会不会说"。真正的投递是 `prompt`，它把 `session/prompt` 发出去，并在同一条管道上收 `session/update` 流和 `stopReason`。

实测（OpenCode 2.3.0，Gemini 后端）：

```json
{
  "status": "READY",
  "stop_reason": "end_turn",
  "delivery_state": "AGENT_RESPONDED",
  "agent_text": "PONG2",
  "agent_acknowledged": false,
  "counts": { "available_commands_update": 1, "agent_message_chunk": 1, "usage_update": 1 },
  "usage": { "used": 14217, "size": 1048576, "cost": { "amount": 0, "currency": "USD" } },
  "elapsed_seconds": 11.739,
  "contained": true,
  "tree_stopped_verified": true,
  "pipe_drained": true
}
```

这是 AEP 第一条**自带回读**的通道：回复和请求走的是同一根管子，没有 OCR、没有转写、没有焦点要求。`used: 14217` 也证明这是真实的模型调用，不是空转。

但它**仍然不是 ACK**。`agent_acknowledged` 恒为 `false`，理由写在输出里：提示词里没有任何一句要求对方确认"我接下了这个任务"，所以没有这个信号。把 `AGENT_RESPONDED` 读成 `AGENT_ACK` 是在发明一个从未发出的信号。

四种投递状态，刻意分开：

| `delivery_state` | 含义 |
|---|---|
| `NOT_SENT` | 传输层就没发出去 |
| `AGENT_SILENT` | 回合完成了，但一个字没说 |
| `AGENT_RESPONDED` | agent 的模型确实为本会话产出了文本 |
| `AGENT_REFUSED` / `TURN_CANCELLED` | `stopReason` 为 `refusal` / `cancelled` |

`AGENT_SILENT` 单列的理由：`stopReason` 存在但无文本，是一个"完成了但什么都没说"的回合。把它算成回应，就是把沉默变成回执。

### 6.6 这一条是 P2 抓出来的

第一版 `prompt` 报 `child_stopped: true`，而且它是**真的**——直接子进程确实停了。但普查发现 `opencode.exe serve --service` 还在跑，启动时间正好是探测发起的那一刻。

三个连锁缺陷，全部实测：

1. **杀直接子进程不等于杀树。** OpenCode 会拉一个常驻 `serve --service` 守护，它继承了子进程的 stdout 写端。
2. **因此 `close()` 会阻塞。** 关闭一个另一线程正在 `read()` 的管道，要等那次读完成；而读要等**所有写者**放手。实测：一个本来不到 1 秒的回合，`close()` 卡了 **60.3 秒**，正好是那个守护的生命周期。
3. **`tree_stopped: True` 在无容器时是假的。** 它只证明了直接子进程。

修法：Windows 用 `windows_job.Job`（`KILL_ON_JOB_CLOSE`）把子进程整棵树装进去，POSIX 用 `start_new_session=True` + `killpg`；`close()` 改成"先杀树 → join 读线程 → 再关管道"；字段改名为 `tree_stopped_verified`，无容器时如实为 `False`。

**补充（v0.6.94）：POSIX 上的"无容器"不等于"无法验证"。** 第一版在 `job is None` 分支把 `tree_stopped_verified` 硬编码成 `False`，注释写的是"没有 Job 就无法枚举整棵树"——这句在 POSIX 上是错的，进程组本身就是可枚举的句柄。现在 `_group_survivors(pgid)` 按 `/proc/<pid>/stat` 的 pgrp 字段（按 `comm` 最后一个 `)` 切尾，字段依次为 state/ppid/pgrp/session）扫描，排除状态 `Z` 的僵尸（父已死、清理归 init，算成活的会把已停止的树报成还在跑），`_verify_group_gone()` 轮询到 3 秒 deadline。`contained` 也从"`os.name != "nt"` 就声称有机制"改为检查 `os.getpgid(pid) == pid`。

对比实测（同一个假 agent，同一个孙进程）：

| | 耗时 | `contained` | `tree_stopped_verified` | `pipe_drained` | 孙进程存活 |
|---|---|---|---|---|---|
| 有容器 | **0.31 s** | true | true | true | **否** |
| 无容器 | 2.32 s | false | false | false | **是** |

孙进程测试也验证过**敏感性**：把 `_contain` 打桩成返回 `None`，该测试必须失败；它确实失败。一个不会失败的测试等于没写。

附带说明：作业名必须匹配 `windows_job._name` 的 `AEP(Validation|External|Probe|Resident)-<32 hex>`。第一版用 `AEPAcp-<hex>` 被拒绝，`_contain` 静默返回 `None`，于是"有容器"变成"没有容器"而没人发现——这正是"返回 `None` 必须上报"的理由，`contained` 字段就是为此存在的。复用 `AEPProbe-` 前缀而不是新增第五个，是因为那个允许列表刻意收窄（防止损坏的回执把模块指向无关的作业对象），为了命名偏好放宽它不值得。

46 个测试。

### 6.1 只有 Linux 看得见的那条：`_stop_group()` 从未执行

v0.6.93 的 CI 在 Ubuntu 两条腿上各红两次，报的是同一对断言：

```
AssertionError: True is not false : grandchild 2622 survived the turn
self.assertTrue(result["tree_stopped_verified"])  ->  False
```

两条都是真话。`close()` 的第一行是 `process, self._process = self._process, None`，而 `_stop_group()` 的第一行是 `if os.name == "nt" or self._process is None: return`——**它读的是刚被清空的字段，所以在 POSIX 上每次都立刻返回，一次都没执行过**。直接子进程仍然死掉，因为后面还有一个显式 `terminate()`/`kill()` 循环；孙进程因此活下来。这正是本模块要修的那个缺陷，在修法内部复刻了一遍。

三处修正：`_stop_group(process)` 收参数并返回 pgid；`tree_stopped_verified` 改为按进程组实际验证（见上）；`contained` 改为检查而非推断。

这条缺陷为什么本地全绿、Windows 全绿：Windows 走的是 Job 分支，POSIX 分支在那台机器上**根本进不去**。所以"两条分支都测"不够，必须让分支**在任何平台都能被跑**——`SIGKILL` 在 Windows 不存在，`_GROUP_SIGNALS` 改用 `getattr` 构造，`_PosixShim` 只替换本模块的 `os` 引用（patch 真的 `os.name` 会让 `pathlib` 去造 `PosixPath`）。新增 5 个测试，其中一个断言的是**信号真的发出去了**，这条断言旧代码在任何平台都过不了。


---

## 7. 明确没做的

- `dispatch_depth` 的 `AEP_DISPATCH_DEPTH` 环境变量仍然存在，但只作为**辅助**信号；GUI 会话读不到它，所以它不能单独决定任何事。
- `target_cooldown` 没有接进 `commander.tick()` 的 `READY_AFTER_BUSY` 续跑路径，`AGENT_BUSY` 造成的 `DEFERRED` 仍不会被自动续跑。
- `process_census` **没有**收割动作，也没有把 `REAP_CANDIDATE` 接给任何自动清理流程。接之前需要一个人明确批准。
- 当前正在跑的常驻进程（`supervisor` 55172、`agentd` 85604）是改动**之前**启动的，不带戳。它们会在下次守护重启后自然获得身份，本轮**没有**为此重启常驻宿主。
- ACP 只做到 `initialize` + `session/new` + `session/prompt`。`session/load`、`session/update` 的完整语义（计划、子 agent、上下文压缩）没消费——目前只统计它们、不解释它们。
- 只验证了 OpenCode 一个实现，且它是本机唯一实现。ACP 是否成为 AEP 的正式通道，取决于能否至少再验证一个厂商实现，以及能否在失败时回退到 UIA。
- `prompt` 遇到 `session/request_permission` 一律拒绝（回 `cancelled`）。这意味着**需要执行工具的活儿走不通**：这条通道目前只搬文字，不搬授权。放开它需要一次单独的决定。

---

## 8. 命令

```
aep coord-dispatch-depth --agent <名字> [--strict]
aep coord-target-cooldown --agent <名字> [--strict]
aep coord-proc-census [--all] [--verdict V] [--limit N] [--strict]
aep coord-acp-probe [--cwd DIR] [--timeout S] [--initialize-only] [--strict] -- <命令...>
aep coord-acp-prompt --apply [--cwd DIR] [--timeout S] [--text T | --text-file F] [--strict] -- <命令...>
```

前三个只读，`--strict` 把"有问题"变成退出码 1，便于放进 CI 或看护任务。`coord-acp-probe` 会起一个短命子进程但只握手。`coord-acp-prompt` **必须带 `--apply`**——它会把提示词真的送到另一个 agent，在清单里标注为 `irreversible`（对方已经读了，本机收不回来）。
