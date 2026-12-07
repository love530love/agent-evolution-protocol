# 多目标扇出生产验收记录（2026-12-07）

> 目的：把 `agentd --apply` 推到生产 `coordination` 根，做**一次真实的多目标扇出派工**，
> 逐目标记录它到底走到哪一步。判据不是"接口返回 200"，而是每张订单自己的 `attempts`
> 与落盘回执。**没有任何一个目标是靠猜或靠放宽断言变绿的。**

## 1. 结论先行

| 目标 | 最终状态 | 证据 |
|---|---|---|
| `workbuddy3` | **AGENT_ACK** | `AGENT_REPLY_VERIFIED`，`task_delivered=true`，`agent_accepted=true` |
| `chatgpt` | **AGENT_ACK** | 同上 |
| `qoder` | DEFERRED `EXECUTOR_TOO_LOW` | 目标以管理员运行，执行器 standard；UIPI 单向拦截 |
| `github_copilot` | DEFERRED `NO_WINDOW` | 客户端未运行；自动启动会开新会话，属假投递 |

聚合读回（定稿轮 `EVT-4939DB8D31`）：

```json
{"overall": "PARTIAL_ACKED", "claim": "AGENT_ACK",
 "result_claim": "NOT_CHECKED",
 "summary": {"targets": 4, "queued": 4, "acked": 2, "not_queued": 0}}
```

`result_claim` 恒为 `NOT_CHECKED`：ACK 只证明"对端认领了这个事件号"，
不证明任务做完了。这条没有因为两个目标变绿而放松。

## 2. 六轮演进：每一轮只推一格

每轮都是**先发真实订单、再读回执、再修一个卡点**，不做批量猜测。

| 轮 | 事件 | 暴露的卡点 | 处理 |
|---|---|---|---|
| R1 | `EVT-9C53D24FA6` | `UNREGISTERED_CLIENT` / `SESSION_FINGERPRINT_MISMATCH` / `WINDOW_NOT_UNIQUE`×2 | 只取证，不修 |
| R2 | `EVT-6357EF0B52` | 门往前移一格：`EXECUTOR_TOO_LOW`、`PREINPUT_NOT_READY`、指纹仍不符 | 修锚点 + 重录 qoder 指纹 |
| R3 | `EVT-DA71602DCA` | 三个目标都到 `WINDOW_FOUND`，但 `NO_WINDOW` 复现 | 定位到 `_pids_for` 返回 0 个 pid |
| R4 | `EVT-337C1E2C10` | **workbuddy3 首次 AGENT_ACK**；chatgpt `MODEL_NOT_VERIFIED` | 修 exe/进程名/模型标识 |
| R5 | `EVT-323D83EB80` | **chatgpt 首次 AGENT_ACK** | 修聚合漏读 |
| R6 | `EVT-4939DB8D31` | 定稿：2/4 闭环 | 记录，不粉饰 |

## 3. 卡点的真实成因（不是"环境问题"四个字）

### 3.1 `WINDOW_NOT_UNIQUE`：两个客户端被同一条匹配规则命中

`workbuddy3` 的 `window_titles: ["WorkBuddy"]` 是**子串**匹配，把 `WorkBuddy AI`
（pid 6196，属 `workbuddy_ai` 客户端）也捞了进来。`chatgpt` 同理，把 Chrome 标签
`ChatGPT - Google Chrome` 当成第二个窗口。

修法（结构性，不是加锚点绕过去）：
- `clients/workbuddy3.json` 增加 `"window_titles_exact": true`
- `ui_profiles/chatgpt.json` 保持锚点绑定 pid 35636（`ChatGPT.exe`，非 Chrome）

### 3.2 `NO_WINDOW`：profile 钉的 exe 已经不存在

`uia3._pids_for()` 按 exe 精确匹配（或落在 `allowed_exe_roots` 内），两个 profile 都钉了死路径：

| 客户端 | profile 里的 exe | 实际运行 |
|---|---|---|
| `chatgpt` | `OpenAI.Codex_26.1111.2228.0\app\ChatGPT.exe` | `OpenAI.Codex_26.1201.5006.0\...`（Store 已更新） |
| `workbuddy3` | `D:\Programs\WorkBuddy\WorkBuddy.exe`（启动器） | `versions\5.12.3\WorkBuddy-app.exe`（真正持有窗口） |

于是 `_pids_for` 返回 `[]`，驱动报 `NO_WINDOW`，而窗口明明在屏幕上。
`workbuddy3` 还多一层：`process` 写的是 `WorkBuddy`，实际进程名 `WorkBuddy-app`。

**注意**：`allowed_exe_roots` 只覆盖**同名**可执行文件的版本目录（`executable_match`
里 basename 必须相等）。启动器 `WorkBuddy.exe` 与 `WorkBuddy-app.exe` basename 不同，
所以"加个版本根"并不能解决，必须把 `exe` 指到真正持有窗口的二进制。

### 3.3 `SESSION_FINGERPRINT_MISMATCH`：会话改名 ≠ 换会话

qoder 记录的指纹来自 2026-11-16（exe `0.5.12`、会话名 `请加入项目协作区`）。
现场是 exe `0.6.2`、会话名 `agent-evolution-protocol`。`compare()` 的 `diff` 只有
`session_marker` 一项，窗口/模型/exe 根都没变——这是**会话改名**，重录指纹是正确动作，
不是"绕过校验"。workbuddy3 的 `diff` 是 `exe, session_marker, model_marker` 三项，
属于真换版本，同样是重录（记录的是实测值，不是手填）。

### 3.4 `MODEL_NOT_VERIFIED`：模型标识过期

profile 钉 `GPT-5.6 Terra`，20448 字符的抓取里一次都没出现。从 UIA 控件枚举读到
输入框工具栏上那个 Button 的名字是 **`GPT-6.1 Terra Ultra`**，按实测值更新。
这个检查本身是对的（防止投到被降级的模型），只是标识会随账号变化。

### 3.5 `EXECUTOR_TOO_LOW`：UIPI 硬墙，且 `unknown` 就是答案

`a11y.elevation(47040)` 返回 `unknown`，其余三个进程都返回 `standard`。
按 `a11y` 自己的语义：**读不到目标 token 恰恰说明目标级别高于调用方**。
所以 qoder 确实以管理员运行，执行器 standard，输入会被静默丢弃。

这一层没有"修法"，只有环境动作：**以管理员身份启动执行器**。代码侧的正确行为是
拒绝并说明原因，而不是"试一下看看有没有进去"。

### 3.6 `github_copilot`：不自动启动的理由

`client_registry.launch()` 的返回里自己写着：
> A new window is a new session; anchor it and hand over full context before relying on it.

新启动的窗口是**新会话**，不携带 `Joining collaboration zone` 那段对话。
自动启动后投递 = 投到一个空会话里，然后报告"已送达"。这是假投递，所以不做。
正确动作是人工打开并恢复原会话，再重录指纹。

## 4. 本次真机暴露的两个代码 bug（已修）

### 4.1 跨目标"取代"误杀（`dispatch_gate.py`）

`not_superseded` 只按 `task` 过滤、排除同 `event_id`，**没有比对 `target`**。
后果：第二次同名 task 的扇出，会把第一次扇出的**其它目标**判为"被取代"并置 `FAILED`。
实测 R1 的 chatgpt 订单被 R2 的 **qoder** 订单终结，回执里还写着那个从没收到消息的收件人。

```python
# 修法：target 是判据的一部分，不是附加过滤
superseded = [... if str(row.get("task","")) == task
                  and str(row.get("target","")) == target   # ← 新增
                  ...]
```

只有发给**同一收件人**的更新订单才能取代旧指令；扇出兄弟之间、跨目标之间永远不互相取代。

### 4.2 聚合漏读已核验的 ACK（`agentd.py::_ack_view`）

`_ack_view` 只读转写总线，忽略了订单自己已经落盘的 `AGENT_ACK` 与 `ack.evidence`。
实测 `EVT-337C1E2C10` 里 workbuddy3 已经 `AGENT_ACK`，扇出仍回 `acked: 0`。

低估不是"保守"——它把唯一能证明投递成功的证据抹掉了，而聚合存在的意义就是回答这个问题。
修法：`accepted = 总线判定 or 订单状态 AGENT_ACK or 订单带 ack.evidence`，
并用 `source` 字段标明这条 ACK 来自哪个证据源（`transcript` / `order_state` / `order_evidence`）。
总线读失败时不再把已核验的 ACK 一起清空。

两条都补了回归测试：`tests/test_dispatch_gate.py`（跨目标不取代、扇出兄弟不取代）、
`tests/test_agentd.py`（无总线事件时按订单证据计入）。

## 5. 运行时数据改动（`coordination/` 不入版本库，需可复现）

以下改动只落在运行时根，**不随版本发布**，但必须记录，否则下次换机器会重犯：

| 文件 | 改动 |
|---|---|
| `clients/workbuddy3.json` | `exe`→`versions\5.12.3\WorkBuddy-app.exe`；`allowed_exe_roots`→`D:\Programs\WorkBuddy\versions`；`window_titles_exact: true` |
| `ui_profiles/workbuddy3.json` | `process`→`WorkBuddy-app`；`exe` 同上；`allowed_exe_roots` |
| `ui_profiles/chatgpt.json` | `exe`→`OpenAI.Codex_26.1201.5006.0\...`；`model_marker`→`GPT-6.1 Terra Ultra` |
| `clients/github_copilot.json` | 新增（仅可达性声明，未观测到窗口、无指纹） |
| `clients/anchors/*.json` | `workbuddy3`→pid 25640；`chatgpt`→pid 35636 |
| `clients/fingerprints/*.json` | `qoder`、`workbuddy3` 按实测重录 |

## 6. 复现步骤

```bash
# 1. 看护链保持 read-only（默认），另起一个 apply 实例，避免和自愈抢 8791
PYTHONPATH=src ./.tools/agent-runtime/Scripts/python.exe \
  -m agent_evolution_protocol.coordination.agentd --coord-root coordination --apply --port 8792

# 2. 入单（一个事件、四个目标）
curl -X POST http://127.0.0.1:8792/dispatch \
  -H "X-AEP-Token: $(cat coordination/agentd/token.txt)" \
  -H "Content-Type: application/json" \
  -d '{"targets":["workbuddy3","chatgpt","qoder","github_copilot"],
       "task":"FANOUT_ACCEPTANCE","sender":"workbuddyai","text":"..."}'

# 3. 走唯一发送路径
curl -X POST http://127.0.0.1:8792/tick \
  -H "X-AEP-Token: $(cat coordination/agentd/token.txt)" -d '{}'

# 4. 读回聚合，逐目标核对 attempts 与回执
curl -s http://127.0.0.1:8792/fanout/<event_id>
```

## 7. 下一步（未完成，不假称完成）

1. **qoder**：需要管理员权限启动执行器（agentd/supervisor），否则 UIPI 永远拦。
2. **github_copilot**：人工打开客户端并恢复到 `Joining collaboration zone` 会话，再
   `coord-client fingerprint --agent github_copilot`。
3. 两个卡点都不是代码缺陷，是环境/会话状态；代码侧的行为（拒绝 + 说明原因）是正确的。

---

## 8. 追加取证（2026-12-07 下午，同一轮继续推进）

### 8.1 19:37 退出：从"无法取证"升级为"可证明不可恢复"

上一版写的是"无法取证"。继续查后可以把话说死——四条通道全部排除，且能解释为什么：

| 通道 | 实测结论 |
|---|---|
| TaskScheduler 操作日志 | `Microsoft-Windows-TaskScheduler/Operational` `IsEnabled=False`，从未记录 |
| Windows 错误报告 | `ReportArchive` 里 12-06 18:00~21:00 **零条** python 相关报告 |
| 子进程 stderr | 旧版 `_default_spawn` 用裸 `Popen(command)`，**不重定向任何流**；Task Scheduler 下无控制台，traceback 直接丢弃 |
| 日志轮转 | `aep-desktop-host.child.log.1` 不存在，旧内容已被下一次启动覆盖 |

时间窗旁证只有一条：`19:35:34 iaStorVD 事件 129 —— 对 \Device\RaidPort0 发出重置`，
距退出约 2 分钟。这是**相关性**，不是因果；当天 129 共 13 次，多数没有伴随退出。

⇒ 结论：19:37 的根因**在本机任何现存通道上都已不可恢复**。v0.6.79 的改法（重定向 + 追加式
退出账本 + 5MB 轮转）不是为了"事后补查"，而是为了让**下一次**退出必然留下证据。

### 8.2 看护链全程 `Limited`，这是 qoder 被拦的唯一原因

```
AEP-DesktopHost        RunLevel = Limited
agentd pid 69416       elevation = standard
```

四个客户端里只有 qoder 读不到 token（`unknown`），其余三个都是 `standard`。
按 `a11y` 语义，读不到就是目标更高。所以 qoder 的 `EXECUTOR_TOO_LOW` 不是配置错误，
是整条执行链级别不够。

项目**已有**窄口子，不要另造：

- `scripts/run-elevated-desktop-order.ps1` —— 只对**一张精确 `DEPOSITED` 订单**调 `commander.dispatch`，
  收据路径必须是 `<CoordRoot>\commander\receipts\elevated\<OrderId>.json`，`allow_launch` 必须为 false
- `scripts/register-elevated-desktop-order-task.ps1` —— 按订单注册 `RunLevel Highest` + `Interactive` + 无触发器的任务（**注册需要管理员**）
- `scripts/start-elevated-desktop-order-task.ps1` —— 校验任务确实是 Highest+Interactive 后启动它（启动不需要管理员）

实测约束：`schtasks /Create /RL HIGHEST` 以普通权限返回 **Access is denied**；
从受限执行环境发起的 `Start-Process -Verb RunAs` 被安全策略拦截。
⇒ 注册这一步**必须由人在桌面点一次 UAC**，无法由 Agent 代劳。

### 8.3 github_copilot：客户端不可启动，但它有一条更好的原生通道

`D:\Programs\GitHub Copilot\github.exe`（713 MB）**不是 GUI 本体**，是一个面向运行中 App 的 CLI：

```
Usage: github [OPTIONS]
Commands:
  open     Open a local directory or GitHub URL
  session  Create and work with sessions in the running GitHub Copilot app
             new / list / status / send / stop
  project  Inspect projects in the running GitHub Copilot app
  chat     Start chats in the running GitHub Copilot app
```

实测：

| 尝试 | 结果 |
|---|---|
| `coord-client launch`（`Popen`） | 进程秒退，无窗口 |
| `os.startfile`（ShellExecute，等同双击） | 无进程、无窗口 |
| `github.exe`（无参数，stdin 被管道） | 阻塞至超时，无窗口 |
| `github.exe open <dir>` | 阻塞至超时，无窗口 |
| `github.exe session list` | `GitHub Copilot isn't running. Open the app, then run this command again.` |

⇒ 本机当前**无法启动该客户端**；`ui_profiles/github_copilot.json` 里那个 Tauri 窗口证据
是 2026-11-22 的旧版本行为，已过期。自动启动属假投递，不做。

**根因已定位（2026-12-07 13:00，用户提供崩溃截图）**：它确实起来了，但在创建 webview 时崩了——

```
Failed to setup app: runtime error: failed to create webview: WebView2 error:
WindowsError(Error { code: HRESULT(0x80080005), message: "服务器运行失败" })
```

`0x80080005 = CO_E_SERVER_EXEC_FAILURE`，即 **WebView2 运行时无法被创建**。
所以"四种启动方式都无窗口"与启动方式无关；`session list` 一直回
`GitHub Copilot isn't running` 也是同一个原因。修复方向在环境侧（修复/重装 WebView2
Evergreen Runtime、或检查 WebView2 用户数据目录权限），不在本仓库代码。

**能力发现（重要，未来优先走这条）**：一旦 App 在运行，`github session list/status/send`
是一条结构化原生通道——不需要 UIA 定位输入框、不需要 OCR、不受 UIPI 打字限制，
比现有 `uia` 路径可靠得多。届时应新增 `transport: "copilot-cli"` 适配器，而不是继续修 UIA profile。

