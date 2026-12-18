# 厂商 CLI 会话原语实测与移植评估（2026-12-18）

- 实测人：`workbuddyai`
- 范围：`codex` 0.172.0 / `claude` 2.1.334 / `qodercli` 1.1.80 / `codebuddy` 2.191.3 / `copilot` 1.0.124-3（均在本机 PATH 上）
- 方法：每个 CLI 用非交互模式建一个带暗号 `QINGJIAO-7319` 的会话并记下 session id，再按 id resume 问「暗号是什么」——**只有 resume 回出暗号才算端到端真跑通**。没有改任何 CLI 配置，没有登录新账号。
- 探针目录：`K:\PythonProjects5\agent-evolution-protocol\.local\cli-probe\`（未跟踪）

## 0. 结论表

| CLI | 版本 | 列会话（非交互） | 建会话并拿 id | 按 id resume | 端到端真跑通 | 卡点 |
|---|---|---|---|---|---|---|
| `qodercli` | 1.1.80 | ✅ `--list-sessions` | ✅ `-p --output-format json` → `session_id` | ✅ `-p --resume <id>` | ✅ 回出 `QINGJIAO-7319` | 无 |
| `copilot` | 1.0.124-3 | ❌ 无 list 子命令；磁盘 `~/.copilot/session-state/<uuid>/` | ✅ `-p --output-format json` → `session.start.sessionId` | ✅ `--resume <id>` | ✅ 回出 `QINGJIAO-7319` | 无 |
| `codex` | 0.172.0 | ❌ 无 list 命令（交互 picker / `codex agents` TUI）；磁盘 `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl` | ✅ `codex exec --json` → `thread.started.thread_id` | ✅ `codex exec resume <id>`（同 thread_id 回显；`--last` 也可） | ⚠️ 只到 API 边界 | ChatGPT 账号配额用尽；默认模型不被 ChatGPT 账号支持 |
| `codebuddy` | 2.191.3 | ⚠️ `ps --json` / `agents --jobs` 报 `No mapping found: POST /internal/ps`；磁盘 `~/.codebuddy/projects/<slug>/<uuid>.jsonl` | ⚠️ 会话文件写了，但空输出 | ⚠️ 同 cwd 接受 id；错 cwd 报 `No conversation found` | ❌ `Authentication required` | 未登录；**错误也 exit 0** |
| `claude` | 2.1.334 | ⚠️ `claude agents --json` 只列活动会话（`[]`）；历史在 `~/.claude/projects/<cwd-slug>/*.jsonl` | ❌ 未能建（模型调用挂住） | ⚠️ 接受 id 后挂住 | ❌ 本地端点没起 | `~/.claude/settings.json` 指向 `http://localhost:1234/`（未监听）+ `google/gemma-4-26b-a4b` |

一句话：**「列会话 + 按 id 恢复」在 CLI 里 qodercli / copilot 已完整跑通；codex 只差账号配额；codebuddy 只差登录；claude 只差一个活着的本地模型端点。** 但五家都解不了「IDE/GUI 里正开着的那个聊天」。

## 1. 逐条细节

### 1.1 codex 0.172.0

- 建会话：`codex exec --json --skip-git-repo-check -C <dir> "prompt"` → JSONL 事件：`thread.started`（`thread_id`）、`item.completed`、`turn.completed`。
- 默认配置 `model = "gpt-6.1-terra"` 被 ChatGPT 账号拒绝：
  `The 'gpt-6.1-terra' model is not supported when using Codex with a ChatGPT account.`
  `gpt-6.1-sol` / `gpt-6.2-sol` / `gpt-6-astra` 同样；`gpt-6-luna` 被接受但返回
  `You've hit your usage limit. Upgrade to Plus ... try again at Jan 14th, 2027 9:39 PM.`
- 恢复：**坑——`-C` 必须放在 `resume` 之前**。`codex exec resume -C . <id>` → `error: unexpected argument '-C' found`（exit 2）；正确写法 `codex exec --json -C . resume <id> "prompt"`。resume 输出同一个 `thread_id`，并提示 `This session was recorded with model X but is resuming with Y`。
- `codex queue --thread <uuid> --message "..."` → `Queued message <msgId> for thread <uuid>.`，exit 0（**不需要模型调用**，可给已有会话排队投消息）。
- 模型目录：`codex debug models` 输出 JSON（是模型表，不是会话表）。
- 磁盘：`~/.codex/sessions/2026/12/18/rollout-2026-12-18T15-31-06-<uuid>.jsonl`；`~/.codex/state_5.sqlite`、`thread_history_1.sqlite`、`queue_1.sqlite`。
- 其他：`codex doctor` 报 499 个 rollout 文件 6.13 GB；3 条 state DB 与 rollout 文件不一致（既有环境状态，不是本轮造成）。

### 1.2 claude 2.1.334

- 列活动会话：`claude agents --json` → `[]`（脚本可用，只含活动/后台会话）。
- 历史会话文件：`~/.claude/projects/K--PythonProjects5-agent-evolution-protocol/044d7cbb-....jsonl`。
- `claude -p --resume <id> "hi"` **接受了 id**（没报 invalid session），但 25 秒无输出被 timeout 杀（exit 124）。
- 原因：`~/.claude/settings.json` 的 `env.ANTHROPIC_BASE_URL = http://localhost:1234/`、`model = google/gemma-4-26b-a4b`；`netstat` 无 1234 监听、`curl` 返回 000。属于**本机端点没起**，不是 CLI 不支持。
- 后台会话原语：`--bg` / `claude agents` / `claude logs <id>` / `claude attach <id>` / `claude stop <id>` / `claude rm <id>` / `claude respawn`。
- stderr 每次 3 条 `NODE_EXTRA_CA_CERTS` 证书警告（每条约 500 字），脚本必须过滤。

### 1.3 qodercli 1.1.80

- `--version` 只打 3 条 `Skipped invalid MCP server ... streamableHttp` 警告、不打印版本；版本看 `qodercli status -o json`（`version: 1.1.80`、`logged_in: true`、`user_type: personal_lite`）。
- 列会话：`qodercli --list-sessions`（按当前 cwd 的 project 分组）：`Available sessions for this project (11): 1. <title> (4 days ago) [<uuid>]`；`D:\ShortDramas` 11 条，`K:\PythonProjects5\FlagGems-sglang` 132 条。
- 建会话：`qodercli -p --output-format json "..."` → 单行 JSON：`{"type":"result","subtype":"success","result":"OK","session_id":"b2c11b03-...","duration_ms":16687,"total_credits":1.9,...}`。
- 恢复：`qodercli -p --output-format json --resume <id> "..."` → `result: "QINGJIAO-7319"`（真记住了）。
- 坑：本 shell 的 harness 在 qodercli 跑完后报过一次「命令被安全策略拦截」（输出与退出码正常），不重试。
- MCP 配置有 3 个 server 因 `type: "streamableHttp"` 不被接受而被跳过（应写 `streamable-http`）——既有环境问题。

### 1.4 codebuddy 2.191.3

- 建会话：`codebuddy -p --output-format json "..."` → stdout 空，stderr `Authentication required. Please use /login command to sign in to your account`，**exit 0**；但会话文件仍会写：`~/.codebuddy/projects/<slug>/<uuid>.jsonl`（首行含 `sessionId` 与 `cwd`）。
- 恢复：`codebuddy -p -r <id> "..."`；同 cwd 接受 id 然后报认证失败；不同 cwd 报 `No conversation found with session ID: <id>`——**两种情况都 exit 0**。
- `codebuddy ps --json` → `No mapping found: POST /internal/ps`；`codebuddy agents --jobs --all` → `No mapping found: POST /internal/agents`（本 shell env 下）。
- 试过 unset `CODEBUDDY_API_KEY_DISABLED` / `CODEBUDDY_API_KEY_HELPER_DISABLED`，无效。
- 会话按 cwd 的 slug 分目录（实测 `k-PythonProjects5-agent-evolution-protocol-.local-cli-probe`）。
- 结论：**退出码不可信**——接入时必须看 stdout/stderr 内容，不能只看 rc。

### 1.5 copilot 1.0.124-3

- 建会话：`copilot -p "..." --output-format json` → JSONL：`session.start`（`data.sessionId`）、`assistant.message`（`data.content`）、`result`（`data.exitCode`）。
- 恢复：`copilot -p "..." --resume <id> --output-format json` → `assistant.message.content = "QINGJIAO-7319"`（真记住了）。
- 模型：`mai-code-2-flash`。
- 列表：`copilot sessions` 只有 `import` 子命令；`--resume` 不带值是交互 picker；磁盘 `~/.copilot/session-state/<uuid>/` 与 `~/.copilot/session-store.db`。
- `--session-id <id>` 可指定新会话 id 或按 id 恢复。
- **两个脱敏陷阱**（2026-12-18 接入 `CopilotAdapter` 时实测定位）：
  - `result` 事件的 `sessionId` 是 CLI **自己脱敏过的**（1 个字符换成 `******`，36 位 UUID 变 41 字符，如 `fec389******8-58e0-...`）。拿它去 `--resume`：`resume-auto-cd` 把它当路径组件 → `os error 123`（`*` 非法文件名字符），随后报 `No session, task, or name matched '<id>'`；日志 `~/.copilot/logs/process-*.log` 第 2 行就是这个 WARNING。真实 id 只认 `session.start.data.sessionId`（与 `session-state/<uuid>/` 目录名一致）。
  - stdout 流里 token 样式的文本会被换成 `******`（`QINGJIAO-7319` → `QINGJIAO-73******9`），但落盘的 `events.jsonl` 是原文。回执文本要保真，应在含 `******` 时回读会话文件，逐段匹配后才采信。
  - 排查提示：会话建好立刻可 resume（实测间隔 0.7s 也成功），此前「要等一会儿」的假象来自用脱敏 id 轮询永远查不到。
- **非交互模式拒绝一切未授权工具**（2026-12-18 真机 kill 演练时实测）：`-p` 不能弹审批，没有 allow 规则的 tool 请求一律拒绝。`copilot -p "读工作区 README..."` 根本不读文件、直接凭先验编答案（本轮答成了完全无关的项目内容，验收判据如实判 fail）；加 `--allow-tool=read` 后同一问题正确输出 `ticket_utils|format_ticket|is_overdue`。⇒ `CopilotAdapter.resume` 默认带 `--allow-tool=read`（最小权限），可用 `AEP_COPILOT_ALLOW_TOOLS=read,write,shell(git status)` 放宽，设 `none` 还原全拒绝。

## 2. qodercli `--remote-session` 桥：实测不通

试了三类 id，全部失败：

| 试的 id | 来源 | 结果 |
|---|---|---|
| Qoder IDE 的 tab sessionId（如 `046ba8ad-6d99-4479-9d06-c9cefa6f13dc`） | `%APPDATA%\Qoder\User\workspaceStorage\<hash>\state.vscdb` 的 `aicoding.chat.tabs` | `Error loading remote session: session_load: HTTP 400 invalid session_id`（exit 0） |
| qodercli 本地会话 UUID | `--list-sessions` | 同上 400（短 id 时 exit 42） |
| Qoder 桌面 app 的远控绑定 id（`qs_01m833wzb17bdxxr8yhe9yfxnz` 等） | `%APPDATA%\com.qoder.app.stable\remote-control.sqlite` 的 `rc_ingress_bindings`（`local_id` UUID ↔ `remote_id` `qs_...`） | 格式被接受，`HTTP 404 session not found`（新旧各试一个都 404） |

结论：

- `--remote-session` 面向的是 Qoder 的 remote-control / 云会话（id 形如 `qs_...`），**不是本地 IDE 聊天**。
- IDE 的 tab sessionId 只在 `state.vscdb` 里；**IDE 聊天正文不在本地磁盘**——在 `%APPDATA%\Qoder` 与 `~/.qoder` 里搜 sessionId 只命中 `workspaceStorage\...\chatEditingSessions\<id>\state.json`，没有对话正文。
- `qodercli --list-sessions` 的 132 条里没有 IDE tab 的那两个 id；`~/.qoder/projects/` 里也没有它们的 jsonl。⇒ **CLI 会话库与 IDE 会话库是两套**，`--remote-session` 不能当桥。
- 旁证：`%APPDATA%\com.qoder.app.stable\remote-control.sqlite` 有 `rc_ingress_bindings` 57 条、`rc_ingress_deliveries` 661 条；`remote-control/sessions/<hash>/<session>/` 存的是会话工作目录里的产物（py 脚本、png），不是对话。

## 3. 能否移植/复刻到其他 agent

### 3.1 CLI 方案成立的四条原语

1. **非交互 print 模式 + 机器可读输出**（JSON/JSONL）里带 session id；
2. **按 id resume**（同一会话续上下文）；
3. **会话按 cwd/项目分目录落盘**（可只读列会话）；
4. （可选）**队列/attach** 给已在跑的会话投消息（`codex queue` / `claude --bg`+`agents`+`logs`+`attach` / `codebuddy --bg`+`attach`）。

### 3.2 五家覆盖度（实测）

- 全通：`qodercli`、`copilot`。
- 半通：`codex`（缺 list，配额耗尽）、`codebuddy`（缺登录、exit 0 陷阱、`ps` 坏）、`claude`（缺活端点）。
- **能解的**：按 id 定位并恢复一个 CLI 会话（含标题列表、按 cwd 过滤）。
- **不能解的**：IDE/GUI 里正开着的那个聊天（Qoder IDE 已实测；其它 Electron IDE 同理，除非它把会话暴露成 API）。

### 3.3 复刻到没有 CLI 的 agent（GUI-only）

按可行性排三条路：

1. **只读磁盘索引（list 可复刻）**：
   - VS Code 系（Qoder 等）：`workspaceStorage/<hash>/state.vscdb` 的 `aicoding.chat.tabs` → `{tabId, sessionId, title}`；`workspace.json` 给 workspace 路径。
   - `~/.claude/projects/<slug>/*.jsonl`、`~/.codex/sessions/**/rollout-*.jsonl`、`~/.copilot/session-state/<uuid>/`、`~/.codebuddy/projects/<slug>/*.jsonl` 都是现成会话索引。
   - → 可做一个 `session_index` 适配层：输入 agent 名 + cwd，输出 `[{session_id, title, updated_at}]`。
2. **resume/派工**：有 CLI 的走 CLI（`-p --resume <id>` 等）；没有 CLI 的回到 AEP 现有 UIA/OCR 路径（`wake_adapters/uia_session.ps1` 的 `select_session` + 键入）。
3. **远程/桥接**：Qoder 的 `--remote-session` 只认 `qs_...`；WorkBuddy 桌面是 Electron，本地数据在 `%APPDATA%\WorkBuddy`（LevelDB/Local Storage），本轮未找到可直接列会话的文件；它的 CLI 伴生就是 `codebuddy` CLI（WorkBuddy 通过 env 注入 `CODEBUDDY_*`，本 shell 里 `codebuddy` 未登录）。

### 3.4 建议的 AEP 适配接口（草案，未实现）

```text
list_sessions(agent, cwd) -> [{session_id, title, updated_at, source}]
resume(agent, session_id, prompt, cwd, timeout) -> {exit_code, text, session_id}
send(agent, session_id, text) -> {accepted, transport}   # CLI queue / UI 键入
```

- 每个 agent 一个 adapter：`cli`（qodercli / copilot / codex / claude / codebuddy）+ `disk_index`（所有）+ `ui_fallback`（GUI-only）。
- 验收判据：只有 **resume 返回上一轮暗号** 才算端到端通（本轮用 `QINGJIAO-7319` 暗号法验证）。
- 陷阱清单：
  - 退出码不可信：`codebuddy` 错误也 exit 0；`qodercli --remote-session` 错误也 exit 0。
  - `codex exec resume` 的 `-C` 要放在 `resume` 之前。
  - `codebuddy` 的 `-r` 按 cwd 分库，换目录就 `No conversation found`。
  - `claude` 每次 stderr 3 条证书警告；且受 `~/.claude/settings.json` 的本地端点支配。
  - `qodercli` 有 3 个 MCP server 因 `streamableHttp` 拼写被跳过。
  - `copilot` 的 `result.sessionId` 是脱敏串（`******`），不能当会话身份回填；stdout 里的 token 样式文本同样被脱敏，原文只在落盘 `events.jsonl`。

### 3.5 本机其它 agent 的普查（看模式能否泛化）

`PATH` / `D:\Programs` / `%APPDATA%` 上还有一批 agent，逐个看了有没有 CLI 伴生：

| 名字 | 形态 | 有没有会话原语 |
|---|---|---|
| `doubao` 2.41.1（豆包 CLI，`doubao-cli` 是另一个工具） | CLI | **有全套**：`--list [--limit/--all]`、`--resume [会话ID] [-p]`、`-c`、`delete`、`rename`、`--export`、`-C <目录>`、`-p`、`acp serve`。`auth status` 登录成功；但 `--list --limit 5` 报 `internal_error: 等待后台任务服务启动时连接中断...共享服务连接已断开`（harness 同时报安全策略拦截，未重试） |
| `cursor` 3.33.34 | CLI shim | 不是会话 CLI：usage 是 `grok-build` 的 diff/merge 工具，无 list/resume |
| `codexpro` | 启动器 | `setup/start/inspect/review/execute-handoff` 等，包 codex/opencode 的 handoff，不是会话库 |
| `openclaw` | npm 全局 | 安装坏了：`Cannot find module ...openclaw.mjs` |
| WorkBuddy 桌面 | Electron | 本地数据在 `%APPDATA%\WorkBuddy`（LevelDB / Local Storage），本轮没找到可直接列会话的文件；它的 CLI 伴生就是 `codebuddy`（宿主通过 env 注入 `CODEBUDDY_*`） |
| WorkBuddy AI 桌面 | Electron | `%APPDATA%\WorkBuddy AI` 为空目录（未用）；`WorkBuddyAI.exe` 的 CLI 伴生同 `codebuddy` |
| Qoder IDE | Electron IDE | 会话列表在 `workspaceStorage\*\state.vscdb` 的 `aicoding.chat.tabs`；**无 resume 桥**（§2） |
| Qoder 桌面 app | Electron | 有 `remote-control.sqlite`（`qs_...` 远控会话），`--remote-session` 只认这个 |

结论：**这套四原语（print+JSON / resume by id / 磁盘会话索引 / 队列或 attach）是厂商 CLI 的通用形态**——qodercli、copilot、doubao 三家都把 `--list` 和 `--resume` 做成了正式命令；codex/claude 有 resume 但 list 只在 TUI/文件里；GUI-only 的桌面应用（WorkBuddy、Qoder IDE）目前没有稳定的会话 API，只能靠磁盘索引（只读）+ UIA/OCR（写）。

## 4. 本轮没做的

- 没改任何 CLI 配置；没登录 codebuddy；没起 claude 的本地模型端点。
- 没测 `qodercli --remote`（会创建云任务）与 `--remote-control`（会起 daemon）。
- `doubao` 只测了版本/登录/`--list`（失败）；没测它的 `--resume`。
- 没在 AEP 源码里实现 adapter（本轮只做实测与评估）。
