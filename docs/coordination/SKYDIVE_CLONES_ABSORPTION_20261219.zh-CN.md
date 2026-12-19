# 四个 Skydive 替代/客户端项目可吸收能力评估（2026-12-19）

用户给出四个仓库，问 AEP 有无可吸收的项目能力：

- <https://github.com/walidboulanouar/freefall>（Python，MIT，约 3.1 万星）
- <https://github.com/ThinkFlowLab/openSkydive>（Python，Apache-2.0，约 133 星）
- <https://github.com/Valen-Team/open-skydive>（JavaScript/Electron，Apache-2.0，约 397 星，v0.6.1）
- <https://github.com/colonelpanic8/freefall>（Rust + Kotlin，MIT，约 244 星）

四者都是 2026-12-15 前后出现的「OpenAI Skydive 开源替代 / 非官方客户端」：语音或文本驱动桌面操作 + 点击审批 + 只读/干跑默认 + MCP 接入。本文按既有吸收文档格式写：**它是什么 → AEP 已经有什么 → 差距是什么 → 决定**（融入有代码/测试，不融入写明理由）。

## 0. 结论先行

### 本次融入（一个小模块 + 执行器接入 + 一个只读 CLI）

四个项目各自实现了一套「桌面输入安全门」，而 AEP 的 `policy_executor` 此前只按**动作名**拒绝 `bash`/`shell`，从不检查 `type` 的**文本内容**或 `keypress` 的**按键组合**：把 `rm -rf /` 打进终端、按 `Win+R`，在旧执行器眼里只是普通步骤。本次把四者共有的模型落成一个模块 `coordination/safety_gate.py`（`schema: aep-safety-gate-v1`），不照抄任何一家的代码。

| # | 来源 | 能力 | 落地 | 验证 |
| --- | --- | --- | --- | --- |
| 1 | `walidboulanouar/freefall` 的 `gate` crate（`rules.rs` / `deny.rs`） | 三值判定 `Allow / Confirm / Deny`；内容级硬拒绝（POSIX 危险 shell 文本、Windows 经 `cmd`/`powershell`/`start` 包装的破坏性命令、编码命令、Defender 篡改、ANSI-C 转义、隐形字符拼命令）；平台组合键表；正则回溯超限**失败即拒绝** | `safety_gate.py`：`evaluate(kind, value, …)` 返回 `allow/confirm/deny` + `reason` + `rule` + `floor`；硬拒绝在规则表和 Windows 命令分段器里；Python 没有回溯预算 ⇒ 等价做法是 2000 字符输入上限（与 freefall 的 `type` 上限一致）+ 注册期嵌套量词检查 + `except → deny` | `tests/test_safety_gate.py` 的 `TestHardDenyIsContentLevel`、`TestFailsClosed` |
| 2 | `Valen-Team/open-skydive` 的 `src/safety-floor.mjs` | 审批策略 `always / smart / turbo`；**Turbo 永不从持久化恢复**（迁移时降为 `smart` 并报告 `turbo-cleared`）；不可豁免安全底线：终端输入、敏感/密码控件、密钥样文本、高危动词（中英文）、多行输入、危险快捷键 | `safety_gate.py`：`ASK_POLICIES`、`migrate_ask_policy`、`resolve_ask_policy`、`evaluate` 的 `floor` 标志（`turbo` 只降级 `soft` 规则，`deny` 与 `floor` 永远保留） | `TestAskPolicyNeverRestoresTurbo`、`TestConfirmationFloors`、`TestAskPolicies` |
| 3 | `ThinkFlowLab/openSkydive` 的 `bridge/openskydive_bridge/confirmation.py` | 把步骤标题转成确认问句与按钮动词（`question_for` / `allow_label` / `take_over_question`） | `safety_gate.py` 的 `question_for` / `allow_label` / `take_over_question`；每个 `confirm` 决定带 `prompt: {question, allow_label}` | `TestConfirmationWording` |
| 4 | `walidboulanouar/freefall` 的「首次运行 dry run」与 `colonelpanic8/freefall` 的「本地拒绝畸形请求」 | 未确认前只出计划不动作；畸形输入在本地拒绝而不是打进别的 app | `policy_executor.PolicyExecutor(..., safety_policy=…)`：`deny` 停为 `SAFETY_DENY:<reason>`，`confirm` 停为 `NEEDS_CONFIRMATION:<reason>`（交给人），`always/smart/turbo` 可选；`coord-policy validate --safety-policy` 干跑可见；`coord-safety-gate` 只读评估单个输入 | `TestExecutorIntegration`、`TestCli` |

### 明确不融入（本轮）

| 来源 | 能力 | 为什么不做 |
| --- | --- | --- |
| `ThinkFlowLab/openSkydive` | `region_guard.py` 区域守卫（`watch_and_click`：分块灰度对比、区域内新文字检测、`_misread` 排除） | 需要截图 + 像素/OCR 栈；本环境无 Pillow、无 tesseract Python 依赖，且 AEP 的桌面输入路径不是「循环 watch-and-click」模型。AEP 已有 `overlay_detector.py`（只分类不点击）与 `action_report` 的 `not_checked` 诚实盲点；记为候选，等有真实 watch 场景再做。 |
| `ThinkFlowLab/openSkydive` | overlay pill（⌥Space 全局唤起）+ openJiuwen `DeepAgent` | 产品 UI 与第三方 agent 框架依赖，不是协议机制；AEP 的入口是 CLI 与 `aep do`。 |
| `Valen-Team/open-skydive` | MCP 四能力分离（observation scope / visual verification / annotations / execution）与「standalone `full-screen` vs desktop bridge `desktop-shared` 绝不静默回退」 | AEP 的 `desktop_providers.CAPABILITY_STATES` + `plan()`（只出计划、`execution_started: false`）+ `docs/coordination/DESKTOP_MCP_PROVIDERS.md`（「工具发现不等于原会话投递」「首次写入结果不明确就暂停恢复」）已表达同一约束；再包一层是第二套标准。 |
| `Valen-Team/open-skydive` | 本地 ASR + OCR + 点击审批的 Electron 桌面应用 | 产品形态，不是协议机制；AEP 不提供桌面 GUI 审批窗，显式开关（`--apply`、`--force-takeover`、UAC）与 `confirm` 决策已覆盖「必须显式确认」。 |
| `walidboulanouar/freefall` | 四种输入模式 Dry-run / Background / Drive / Guide | `coord-policy validate` 干跑 + `policy_executor` 的 allowlist / 验证阶梯已覆盖「先计划、后执行、未验证即停」；Drive/Guide 是语音陪伴交互形态。 |
| `walidboulanouar/freefall` | `readiness.json`、`make doctor`、`--ping` provider 连通测试 | AEP 已有 `session_readiness.py`、`coord-deploy-check`、`coord-capabilities`、`aep doctor` 与 `host_capabilities.matrix()`；不造第二份就绪报告。其「就绪文件从不含 key 或文本」的约束已作为本模块的设计规则（决定永不回显输入）。 |
| `walidboulanouar/freefall` | 任意模型 `vendor:model` 薄 HTTP 客户端、本地 Whisper STT、Demo 脚本模型、benchmarks | AEP 不做语音模型路由（额度/成本路由 v0.7.1 已有）；benchmarks 是各自产品的评测集。 |
| `colonelpanic8/freefall` | `@ff` 命名本地动作白名单（`src/actions.rs`：名字/描述/argv 校验、只发 `@ff <name>`、输出视为数据） | AEP 已有 `action_catalog.py`（`aep do` 的具名动作 + `reads_only`/`requires_apply` 声明）与 `send_action_recipe.py`；再加一个模型侧 `@name` 注册表是第二套动作目录，且不带来新的证据语义。 |
| `colonelpanic8/freefall` | WebRTC/SCTP 直连协议（`docs/protocol.md`）、`--probe`、`--context` | AEP 不实现实时语音客户端；其协议实测笔记（不跟随重定向、`input.accepted` 只确认提交、无远程音频不等于没发语音）只作为阅读参考，不移植代码。 |

## 1. `walidboulanouar/freefall`：内容级安全门与失败即拒绝

### 它是什么

一个 Python 写的跨平台桌面语音 agent（macOS 14+ 正式、Windows/Linux 预览）：任何模型（`vendor:model` 字符串）→ Planner 每行一条命令 → 快速 Decision model 判断「是给我的吗？做完了吗？危险吗？」→ **Safety gate** → 四种输入模式（Dry-run / Background / Drive / Guide）。其 Rust 侧 `clients/brain/gate` 是规则层：

- `Action { Allow, Confirm, Deny }` 与 `Verdict { action, reason }`；
- `rules.rs`：硬拒绝/总是确认规则、`needs_risk_check`、按平台（macOS / Windows / Linux）的键组合表（关闭类 `cmd+q`/`cmd+w`/`Alt+F4`/`Ctrl+W` 即使关闭确认也要问；删除类 `cmd+delete`/`Shift+Delete`；发送类 `Cmd+Return`/`Ctrl+Enter`；Windows `Win+R`/`Win+L`；安全导航类直接放行）；
- `deny.rs` / `pypatterns.rs`：`DENY_TEXT`（POSIX 危险 shell：`rm -rf`、`sudo`、`mkfs`、`dd if=`、fork bomb、`curl|sh`、命令替换里取 `curl`、`diskutil erase`、`csrutil disable`）、`WINDOWS_DENY_TEXT`（经 `cmd`/`powershell`/`start` 包装的 `del/rd/diskpart/shutdown/taskkill/bcdedit/remove-item/…`、`format c:`、`sc delete`、`reg delete|import|restore`、`vssadmin delete`、`wmic shadowcopy delete`、`cipher /w`、PowerShell 编码命令、`iex`、Defender 篡改）、`normalize_for_deny`（隐形字符、ANSI-C 转义）、以及 fancy-regex 的回溯上限 `BACKTRACK_LIMIT = 50_000_000`——**超限或任何引擎错误一律拒绝（fail closed）**。

### AEP 已经有什么

- `policy_executor.py`：动作词汇是 AEP 的（`desktop_providers.OPERATIONS`），`FORBIDDEN` 按**动作名**拒绝 shell 类动作，坐标范围校验，未验证即停；
- `action_catalog.py` / `action_verification.py`：`reads_only` / `requires_apply` 声明，缺失检查为 `UNKNOWN`；
- `overlay_detector.py`：只分类不点击；
- `coord-policy validate`：把计划过一遍执行器守卫，干跑零动作。

### 差距

执行器只看动作名，不看内容。`{"name": "type", "text": "rm -rf /"}` 与 `{"name": "keypress", "keys": "win+r"}` 在旧执行器里都是合法步骤；也没有「确认」这一档——只有执行或拒绝。

### 决定：融入（判定模型 + 规则表 + 失败即拒绝）

`safety_gate.py` 实现：

- `evaluate(kind, value, *, policy="smart", platform=None, window=None, label=None)`，`kind ∈ {shell, text, keys, action}`，返回 `{schema, action, reason, rule, floor, downgraded, kind, policy, platform, prompt, note}`；
- 硬拒绝先查规则表，再查 Windows 命令分段器（按 `; & |` 换行切段，剥掉 `@`、盘符/相对路径、`cmd /c`、`powershell -Command`、`start`/`start-process`/`call`/`&`/`.` 包装后看第一个词）；ANSI-C 转义先解码再判（`\x72\x6d -rf /` → `ansi_c_escape`）；隐形字符先折叠（`r\u200bm` → `rm`）；全角 NFKC 折叠（`ｒｍ` → `rm`）；
- **失败即拒绝的 Python 等价物**：Python 的 `re` 没有回溯预算，因此（1）输入上限 `MAX_TEXT = 2000`（与 freefall 的 `type` 上限相同），（2）`pattern_issues()` 在测试里检查所有规则不含嵌套量词（`(a+)+` 是唯一能让有界输入仍爆 CPU 的写法），（3）`evaluate` 内任何异常都返回 `deny / gate_error`；
- 不逐字移植 freefall 的四个巨型正则：它们依赖 fancy-regex 的 possessive/atomic 语法，而 CI 矩阵含 Python 3.10（`re` 到 3.11 才支持 `++`/`(?>…)`）。规则按**高危类别**重写为可读模式，并在测试里逐条钉住。

## 2. `Valen-Team/open-skydive`：审批策略与不可豁免底线

### 它是什么

Electron 桌面应用（本地 ASR + OCR + 点击审批，中英文，Single/Dual 模式）。`src/safety-floor.mjs` 是纯 ESM 的共享契约：

- `ASK_POLICIES = ['always', 'smart', 'turbo']`；
- `migrateAskPolicy(storage)`：显式 `always`/`smart` 保留；显式 `turbo` **降为 `smart`** 并标记 `turbo-cleared`；旧键 `autoOrdinary`/`groupKeyboardApproval` 一次性迁移；读不到就回默认 `smart`；
- `resolveAskPolicy`：主机不支持 turbo 时降级（turbo → smart → always）；未知策略直接抛错；
- `assessSafetyFloor`：终端应用输入、敏感/密码控件、密钥样文本（`sk-…`/`ghp_…`/`AKIA…`/JWT/卡号）、高危动词（中英文，严格词边界，`Bookmarks` 不是 `Book`、`Display` 不是 `Pay`）、多行输入、危险快捷键——**全部不可豁免**；
- 注释里写明了方向：「Keywords can ONLY add confirmation; absence of keywords never proves safety」。

### AEP 已经有什么

- `skill_manifest` 的只读/写风险分级与干跑命令；
- `coord-policy` 的干跑；
- 没有审批策略分层，也没有「底线」概念。

### 差距

AEP 的桌面步骤要么执行要么拒绝，没有「需要人确认」这一档，也没有策略区分「普通步骤」与「永远要问的底线」。

### 决定：融入（策略 + 底线 + 确认档）

- `ASK_POLICIES`、`migrate_ask_policy`、`resolve_ask_policy` 按 `safety-floor.mjs` 语义实现（含 `turbo-cleared`）；
- `evaluate` 先算 `(action, reason, rule, floor)`，再套策略：`always` 把所有非拒绝变成 `confirm`；`smart` 保持规则结果；`turbo` 只把 `soft` 的 `confirm` 降为 `allow`（`downgraded: true`），`deny` 与 `floor` 不动；
- 底线：`terminal_input`（终端窗口名，含中文「终端/命令提示符/命令行」）、`multiline_type`、`secret_text`、`sensitive_field`、`high_risk_action`、`close`/`delete`/`system`/`send` 快捷键；
- 非底线（`soft`）：`shell_command`（普通 shell 命令在 smart 下仍需确认）、`focus_key`（Enter/Space 按下当前焦点控件）、`defender_config` 之外的未知情况归 `unclassified`。

## 3. `ThinkFlowLab/openSkydive`：确认问句

### 它是什么

一个 overlay pill（⌥Space / Ctrl+Shift+Space）+ openJiuwen `DeepAgent` 的桌面 agent。`bridge/openskydive_bridge/confirmation.py` 把步骤标题转成用户看得懂的问句与按钮动词：

- `question_for("sending the reply")` → `"Send the reply?"`（`-ing` 动词表：sending/deleting/paying/submitting/purchasing/buying/entering/typing/emptying/removing/posting/publishing/transferring/confirming）；
- `allow_label("sending the reply")` → `"Send"`；
- `take_over_question("click Save", keys_into="Mail")` → `"Take over your mouse and keyboard to click Save? The keys go to Mail, the app in front now."`；
- `Confirmations` 用 `asyncio.Future` 按 `request_id` 配对回答。

### AEP 已经有什么

确认档此前不存在，因此没有问句生成；`action_report` 的 `next_step` 是给 agent 看的，不是给人点的按钮。

### 差距

`confirm` 决策如果只给一个 `reason` 字符串，调用方还得自己编问句和按钮文案。

### 决定：融入（只取问句生成）

`safety_gate.py` 提供 `question_for` / `allow_label` / `take_over_question` / `confirmation_prompt`；每个 `confirm` 决定带 `prompt: {question, allow_label}`，默认主语按 `kind` 取（`shell` → "Run this command?" / "Run"；`text` → "Type this text?" / "Type"；`keys` → "Press this key combination?" / "Press"；`action` → 步骤标题本身，如 "Send the reply?" / "Send"）。`Confirmations` 的 `asyncio.Future` 配对属于其 UI 运行时，不移植。

## 4. `colonelpanic8/freefall`：本地拒绝与协议笔记

### 它是什么

Unofficial OpenAI Skydive 客户端（Rust + Kotlin）：WebRTC 直连（不跟随重定向、`--probe` 单独检查账号访问）、Linux Wayland/X11/Windows/Android 原生客户端、click-through ink 覆盖层、`@ff` 命名本地动作（`src/actions.rs`：最多 48 个动作、名字 1–48 位小写字母数字空格连字符下划线、描述 ≤160 且无控制字符、argv 非空无 NUL；告诉模型只发 `@ff <name>` 一句话，输出视为数据；`request()` 在本地拒绝畸形请求）。

### AEP 已经有什么

- `action_catalog.py`：`aep do` 的具名动作目录（`reads_only`/`requires_apply` 声明、`aep do --list`）；
- `send_action_recipe.py`：发送动作的证明书（`uia-button` / `explicit-enter`）；
- `dispatch_gate.py`：派工前预览与拒绝。

### 差距 / 决定：不融入 `@ff` 注册表

AEP 的具名动作是**自己的 CLI 动作**（带选项、证据信封、`reads_only` 声明），再引入一个模型侧 `@name` 白名单是第二套动作目录，且不带来新的证据语义。「畸形请求本地拒绝」这一条已通过 `safety_gate` 的 `invalid_input` / `input_too_large` / `gate_error` 与 `policy_executor` 的 `PolicyRefused` 覆盖。其 WebRTC 协议与 `docs/protocol.md` 的实测事实（`input.accepted` 只确认提交、无远程音频不等于没发语音）作为阅读参考，不移植。

## 5. 复现与证据

- 四个仓库元数据（2026-12-19 查询）：`walidboulanouar/freefall`（Python/MIT/约 31,465 星/5,449 fork，macOS 14+ 正式、Windows/Linux 预览）、`ThinkFlowLab/openSkydive`（Python/Apache-2.0/约 133 星/29 fork）、`Valen-Team/open-skydive`（JavaScript/Apache-2.0/约 397 星/101 fork，v0.6.1）、`colonelpanic8/freefall`（Rust+Kotlin/MIT/约 244 星/57 fork）。
- 读过的关键源码：
  - `walidboulanouar/freefall`：`clients/brain/gate/src/rules.rs`、`deny.rs`、`pypatterns.rs`；
  - `ThinkFlowLab/openSkydive`：`bridge/openskydive_bridge/confirmation.py`、`region_guard.py`；
  - `Valen-Team/open-skydive`：`src/safety-floor.mjs`、`docs/mcp.md`；
  - `colonelpanic8/freefall`：`src/actions.rs`、`docs/protocol.md`。
- 本轮落地代码：`src/agent_evolution_protocol/coordination/safety_gate.py`、`coordination/policy_executor.py`（可选 `safety_policy`/`platform`/`focus_window`）、`cli.py`（`coord-safety-gate`、`coord-policy --safety-policy/--platform/--focus-window`）、`coordination/skill_manifest.py`（`coord-safety-gate` 标为只读）。
- 测试：`tests/test_safety_gate.py`（含策略迁移、硬拒绝、失败即拒绝、底线、按键表、策略分层、问句生成、不回显输入、执行器接入与 CLI）。
- 清单计数：131 个命令 / 69 个有说明 / 62 个未记录（未记录数未增，棘轮 64）。
