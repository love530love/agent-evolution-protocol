# 中枢定位、宪章回归与 Copilot 实测

日期：2026-12-11　版本：v0.6.97　范围：宪章回归结论、待改条款、Windows Copilot/AI 层实测、与 OpenClaw 类项目的取舍

---

## 0. 这份文档回答四件事

1. 宪章（`docs/EVOLUTION_EXECUTION_PACT.zh-CN.md` v1.0）在本轮改动后还成立吗，自测说了什么；
2. 宪章有哪几条现在应该改，以及改成什么样才**可验证**（不是更漂亮）；
3. 系统自带 Copilot / Windows AI 那一层能不能融进来；
4. AEP 该不该做成 OpenClaw / QClaw / Hermes 那样的"专用中枢 agent"。

第 4 条是判断题，不是技术题，所以放在最后，并且给的是取舍而不是结论式的推销。

---

## 1. 宪章回归：14/14 通过，但通过的是机制，不是判断

`coord-improvement policy` 当前 **`enforced`**（2026-12-07 切换，有完整 history，中间做过一次 A/B 对照后恢复）。在 `enforced` 下，`VALIDATED/REVIEWED/TRIAL/ADOPTED` 四步都必须持有效 token，旧 `advance` 也不能省。

一键集成验收（`coord-improvement self-test`，隔离工作区 `.ci-acceptance/acceptance_runs/<id>/`）：

```
status = PASSED        14 / 14 checks
actual_test_process = true
scripted_roles = true
independent_agent_review = false
desktop_delivery_verified = false
agent_ack_verified = false
deployment_performed = false
security_sandbox = false
```

14 项逐条：`completion_event_consumed`、`replay_is_idempotent`、`unleased_promotion_blocked`、`brief_evidence_verified`、`real_test_promoted`、`self_review_blocked`、`scripted_reviewed`、`scripted_trial`、`scripted_adopted`、`rollback_recorded`、`journal_chain_readable`、`real_failure_preserves_stage`、`successor_receives_verified_failure`、`explicit_repair_validates` —— 全 `true`。

**这组结果值得肯定的地方，恰好是它承认了自己没做到什么。** 宪章第 44 行原文就写着「`scripted_roles=true` 明确说明复核/试运行/采纳是脚本 API 演练，不是真实独立 Agent 作出技术判断」，并且把 `desktop_delivery_verified`、`agent_ack_verified`、`deployment_performed` 三个字段**恒置 false**。也就是说：**自测没有漂移，宪章预测的结果和自测输出逐字一致。**

反过来看，这也意味着三件事到今天仍然为假：

| 字段 | 为 false 意味着 | 后果 |
|---|---|---|
| `independent_agent_review` | 改进流水线**从未**被一个真实独立的 Agent 审过 | 所有 `REVIEWED` 都是脚本扮演 |
| `desktop_delivery_verified` | 端到端桌面投递没有在验收里被证明 | 只能靠手工派工单证 |
| `agent_ack_verified` | 没有一条 ACK 是在验收链里拿到的 | 「闭环」仍是逐案取证 |

**结论：宪章不用因为本轮改动而改**。v0.6.94–v0.6.97 的四次改动（POSIX 组清理、`aep do` 信封、能力矩阵、`fleet`）没有一条与宪章条款冲突，也没有一条让宪章的自述变成假话。

---

## 2. 该改的六条（按"改了能验证"排序）

下面每一条都给了**可验证判据**——判据不成立的，宁可先不改。

### 2.1 `REVIEWED` 必须记录"复核是怎么做的"（最该改的一条）——**已实现，v0.6.99**

**现状（已核实代码）**：`improvement.py:111` 只做一件事——

```python
if state == "REVIEWED" and actor in {e["actor"] for e in events}:
    raise ValueError("reviewer must differ from author and validator")
```

它检查的是**声明的名字不同**。一个脚本传 `--actor fixture-reviewer` 就通过了。而 `scripted_roles` 这个标记只存在于**验收报告**里，不进入提案自身的 `coord-improvement status`。于是：**一个脚本扮演的 REVIEWED，和一个真实独立 Agent 做的 REVIEWED，在流水线记录里长得一模一样**，唯一区别是一段自由文本 `note`，而自由文本谁都能写。

**建议条款**：`REVIEWED` 转换新增必填 `--reviewer-kind`，取值 `agent-session` / `independent-process` / `human` / `scripted`。`scripted` 允许推进（否则演练做不了），但该提案在 `status` 里恒带 `scripted_review=true`，且**不得计入** `independent_agent_review`。

**可验证判据**：跑一次 self-test，然后 `coord-improvement status --id <那个提案>`，输出里必须能看出 `scripted_review=true`。现在看不出来。

**已落地**：`advance`/`complete` 新增 `--reviewer-kind`（`agent-session`/`independent-process`/`human`/`scripted`），`REVIEWED` 不带它直接报错；标记写进事件，`status` 暴露 `reviewer_kind` 与 `scripted_review`；验收第 15 项 `scripted_review_recorded` 断言它真的落进了日志。旧记录（字段引入之前）返回 `scripted_review: None`——不能证明是脚本，也不能证明是真实复核。

**它不解决什么**：`reviewer_kind` 是**声明**，不是身份认证。把 `scripted` 谎报成 `agent-session` 仍然做得到。它买到的是"诚实的记录从此可区分"，不是"谎报被阻止"。

### 2.2 "同一失败不得重复消耗额度"缺可执行判据

**现状**：宪章第 12 条要求「相同失败无新增证据不得重复消耗额度」。但没有任何东西能判定"相同"。`target_cooldown` 只数 `FAILED` 次数，且明确**不挡人工显式派工**；`DEFERRED` 不算（这是对的——"还没"不是"坏了"）。

**建议条款**：重复尝试必须携带 `why_not` 的**变化**。判据是卡点后移一格：`PRESENCE_STALE → CHANNEL_UNREADY → INPUT_NOT_FOUND` 是进展；两次都是 `PRESENCE_STALE` 不是进展。这是本项目已经用了六轮的验收方法学（`docs/coordination/FANOUT_ACCEPTANCE_20261207.zh-CN.md`），现在只是没写进宪章。

**可验证判据**：`aep do diagnose-delivery --to X` 两次，`blocking_check` 不变且 `why_not` 不变 ⇒ 第二次应判为"无新增证据"。

### 2.3 分工前必须读能力矩阵与可达性快照

**现状**：宪章第 8 条要求「按实测能力分工」，但"实测能力"没有数据来源。现在有了：`aep do capabilities`（8 行，动作本体 **0.08 s**——进程启动另计）和 `aep do fleet`（20 席位，12 s）。

**建议条款**：派工前读这两份之一，并把 `blocking_check` 写进派工单。**不要求读**，只要求**读了就写下来**——因为"我按能力分工"和"我按我以为的能力分工"在事后无法区分。

### 2.4 `UNVERIFIED` 应当成为合格产出

**现状**：宪章第 12 条只列了「可用产物、证伪结论、根因、明确阻塞」四类。**"跑了但无法证明"不在其中**，而这是桌面上最常见的真实状态。缺这一格的结果是：调用方要么把它写成成功（撒谎），要么写成阻塞（夸大）。

**建议条款**：第五类合格产出 = `UNVERIFIED` + 非空 `not_checked`。只要点名了自己没看什么，就是合格的一轮。

**可验证判据**：`aep do` 的退出码 3 已经是这个语义（v0.6.95），宪章引用它即可，不需要新机制。

### 2.5 预算/积分：写成"记账"，不要写成"估算"

**现状**：宪章完全没有成本条款。用户要求「评估各 agent 执行任务所需模型的积分消耗和主动合理分工」——这个方向是对的，但**模型自报的消耗不可信**，就像模型自报的"我做完了"不可信。

**建议条款**：预算只能来自**可观测的调用计数**（子进程次数、token 计数字段、会话轮次），不得来自 Agent 自述。声明预算不等于有预算（宪章第 7 条已有同构表述）。

**为什么先不实现**：现在拿不到稳定的 token 计数。ACP 回执里有 `stopReason` 但没有 usage。**在没有计数的前提下做"积分路由"，产出的一定是猜测**——这正是宪章第 13 条禁止的"奖励虚报完成"的镜像版本。

> **2026-12-12 更正（v0.7.1）**：上一句里的「各家 GUI 客户端不暴露额度」**不准确**，是在只搜了一个层级之后就当成全部层级来写的。用户指出额度计数就在 agent 的侧边栏/设置里；实测下来它确实落盘在 `%APPDATA%\<App>\User\globalStorage\state.vscdb`（SQLite），Qoder 里的 `secret://aicoding.auth.creditUsage` 与 `.userPlan` **确实存在，但被 `v10` Chromium 信封加密**（AES key 在 `Local State` 里受 DPAPI 保护）。
>
> 所以准确的结论是 **`QUOTA_RECORD_ENCRYPTED`——有记录，锁着**，而不是"没有记录"。这个区别不是措辞问题：前者意味着成本路由的障碍是**一个要不要做的决定**（为一个年龄未知的缓存数字造解密器），后者意味着**物理上没有数据**。前者可以推翻，后者只能等。
>
> 结论的方向不变（现在仍不做积分路由），但理由换了：不是"测不到"，而是"**测得到，但要先决定付不付这个代价**"。见 `aep do capabilities` 的 `usage-quota` 行。

### 2.6 新机安装即用：现状与差距要写清楚

**现状**：运行时自足是硬约束（禁止拉起宿主解释器，唯一合格运行时是 `.tools/portable-python/`，自检 `coord-runtime --strict`）。但**"新机安装即用"今天不成立**，因为：

- 能力矩阵里 8 项有 6 项依赖本机已装的 PowerToys（不是 AEP 装的）；
- 各 Agent 客户端（WorkBuddy/Qoder/Codex/Claude…）的 profile 会随升级过期（Store 路径内嵌版本号），过期表现是 `_pids_for` 返回 0 ⇒ `NO_WINDOW`，而窗口明明在屏幕上；
- 没有一个"装完自检 → 报告缺什么 → 只缺什么"的单一入口。

**建议条款**：新增 `aep do self-check`——解释器自足 + 能力探针 + 协作区布局三项合一，输出"这台机器能做什么、缺什么"。**已实现（v0.6.98）**，本机实测 **0.05 s** / `DONE` / `available: 8` / `verdict: READY`。

三个设计决定值得记下来：

- **它不扫 fleet。** "这台机器能不能干活" 0.05 s，"现在谁在线" 12 s；合成一个命令会让诊断在**最忙的机器上最慢**，而最忙的机器恰恰是最可能有人在跑诊断的地方。`fleet` 写进 `next` 和 `not_checked`，并且有一条测试断言它**没有**被扫。
- **叫 `self-check` 不叫 `doctor`。** `aep doctor` 已经存在且覆盖布局目录；两个都叫 doctor、一个浅一个在信封里，以后会被读成自相矛盾。
- **探针抛异常是 `PROBE_ERROR`，不是"缺这个能力"。** 仪器坏了不该让人去装一个他已经装好的东西。

---

## 3. Copilot / Windows AI 层：实测结论是不能融合，原因是它不在这台机器上

在本机（Windows 11 Dev，`DisplayVersion = Dev`，Intel Core Ultra 9 285K）实测：

| 检查 | 命令 | 结果 |
|---|---|---|
| Copilot 应用包 | `Get-AppxPackage -Name *Copilot*` | **0 个** |
| Windows AI 包 | `Get-AppxPackage -Name *Windows.AI*` | **0 个** |
| AI 计算设备 | `Get-CimInstance Win32_PnPEntity \| ? Name -match 'ComputeAccelerator'` | **0 个** |
| NPU 命名设备 | 同上，`-match 'NPU\|Neural'` | **0 个** |
| 跨设备 | `Get-AppxPackage -Name *CrossDevice*` | `MicrosoftWindows.CrossDevice 1.26102.73.0` **存在** |
| 系统通道 | `HKLM:\...\CurrentVersion\DisplayVersion` | `Dev` |

**怎么读这六条**：

- CPU 按规格带 NPU（Core Ultra 9 285K 是 Arrow Lake），但**既没有 `ComputeAccelerator` 设备、也没有任何 NPU/Neural 命名的 PnP 设备暴露出来**。也就是说 `Windows.AI.MachineLearning` 那套本地推理在本机拿不到加速器句柄——能跑 CPU 路径，但那不叫"底层能力"。
- 没有 Copilot 应用包，也没有 `Windows.AI` 包 ⇒ 没有可调用的本地 Copilot API。**Copilot 在 Windows 上不是一套可编程接口，是一个应用。** 它没有 CLI、没有 COM、没有本地 IPC 契约，所以"融合"的唯一途径是 UI 自动化——那是第四档（`ocr`），而能力矩阵的排序原则是 `protocol > file > uia > ocr`。
- `CrossDevice` 存在只说明跨设备框架装了，不代表有可编程投递接口。
- `DisplayVersion = Dev` 说明这是开发通道系统，**今天的缺失不代表正式版也缺**。所以结论只能写"本机现在没有"，不能写"Windows 没有"。

**所以结论是**：Copilot 那一层现在**接不进来**，不是因为难，是因为**它没有可供 AEP 读写的接口**。写一个 UIA/OCR 适配器去点它的窗口，等于把一个"没有状态可查"的东西当成"有状态"来用——正是本项目所有自动化事故的共同形状。

**这条不进能力矩阵**，理由和 v0.6.96 里 OCR 那条一样：矩阵只记录已验证的行。"按我试的方式没加载出来"不等于"没有"。复现命令留在上表，谁要推翻就照着重跑。

---

## 4. OpenClaw / QClaw / Hermes：该抄什么，不该抄什么

先把话说清楚：**AEP 不是"另一个 Claw"，把它改成 Claw 的形状会失去它唯一稀缺的东西。**

### 4.1 它们擅长什么

OpenClaw（Peter Steinberger 2026 年初开源，原名 Clawdbot → Moltbot → OpenClaw，2.0 于 2026-08-30 发布）的定位是**个人 AI 助手**：四层架构、长记忆、沙箱执行、多通道统一入口（微信/Telegram/Slack 等）、会话状态迁到 SQLite。它的价值在于**一个用户、一个助手、一条连续对话**体验做到极致。

Hermes Desktop 也已经作为**对等 Agent 接进过本协作区**（`docs/coordination/ONBOARDING_HERMES_DESKTOP_20260929.md`，2026-09-29）。这件事本身就是答案：AEP 的模型是"别人来接我"，不是"我变成别人"。

### 4.2 AEP 唯一稀缺的东西是**不信自己**

把两者的失败模式摆在一起就很清楚：

| | Claw 类 | AEP |
|---|---|---|
| 核心承诺 | 助手记得你、听你话 | **证明发生了什么** |
| 失败形状 | 答错、忘事 | 假投递、假 ACK、假完成 |
| 主要产出 | 对话 | **证据**（`VERIFIED` / `UNVERIFIED` / `FAILED`） |
| 对"不知道"的态度 | 猜一个答案 | 退出码 3 |

`DEPOSITED` 不是 `AGENT_ACK`，`MESSAGE_VISIBLE` 不是已读，`tree_stopped` 在没有容器时是假的，`alive()` 会说谎，`verified` 是推导的不是声明的——**这一整套"词不能混用"的纪律，是 Claw 类项目不需要的，因为它不对多 Agent 的真实投递负责。** 一旦改成 Claw 的形状（一个对话入口 + 一个记忆库），这套纪律会先变成"太啰嗦"然后被删掉。

### 4.3 该抄的三件

1. **多通道统一入口**。现在 AEP 的投递要逐家适配（UIA / OCR / ACP），每加一个客户端就是一次新工程。Claw 的 adapter 抽象值得抄：**通道是实现细节，投递语义是契约**。
2. **长记忆的"窗口"做法**。v0.6.91 已吸收 SASH 的上下窗（15 条 checkpoint + 120 条帧），但 `should_promote` 至今没人消费、`memory.lower` 没进 prompt。Claw 把记忆当产品做，AEP 现在把记忆当审计账本做——两者不冲突，缺的是**让记忆真的进入决策**。
3. **SQLite 单文件状态**。本项目已经踩过 Windows SQLite 并发首次建库的坑（`isolation_level=None` + DDL 进 `BEGIN IMMEDIATE` + 有界重试，参照 `journal_projection.py`）。这条路是对的，继续走。

### 4.4 不该抄的两件

1. **不该把"一个模型"当中心**。AEP 的假设是**多个厂商的多个 Agent 同时在线，谁都不完全可信**。以单一模型为中心的设计，一旦那个模型额度耗尽，整个中枢就瞎了——而"额度耗尽导致模型不可用"正是用户点出的真问题。
2. **不该把"会话"当唯一状态**。Claw 的会话是 SQLite 里的一段对话；AEP 的状态是**订单账本 + 租约 + 回执 + presence 文件**，四层分开。合并成"一段会话"会让 `AGENT_ACK` 和 `MESSAGE_VISIBLE` 重新混在一起。

---

## 5. 八爪鱼：四个缺口，按能不能验证排序

用户描述的形态是对的：**中枢居中，长程任务不下沉，触手各自出去干活，消息互传并即时唤醒，中枢持续鞭策与换思路。** 现在离这个形态差四格：

| 缺口 | 现状 | 缺什么 | 能不能现在验证 |
|---|---|---|---|
| **① 中枢没有一张全队实时图** | `aep do fleet` 已能一次看清 20 席位（12 s） | 缺"变了就报"——现在只能被问 | 能。轮询 `fleet` 的 diff 即可，不需要新机制 |
| **② 唤醒是单向的** | `coord-send --dispatch` 能发；`AGENT_BUSY` 的 `DEFERRED` **现在按就绪状态续跑**（v0.7.5），三种答案三种处理：`ready` 立刻续、`busy` 等、**`unknown` 退回退避重试** | 缺"对方空了**主动**叫我"——现在仍是中枢去问，不是对方来报 | 能（轮询版已做）；推版需要常驻监听，而常驻进程的孤儿问题刚在 v0.6.94 才收干净 |
| **③ 分工不看成本** | 额度记录**存在但被加密**（`QUOTA_RECORD_ENCRYPTED`，v0.7.1 实测） | 缺"要不要解密"这个决定，不是缺数据 | **能测，但要先付代价**。见 §2.5 的更正 |
| **④ 换思路没有触发器** | 卡点靠人读 `why_not` 判断 | 缺"同一 `why_not` 连续 N 次 ⇒ 强制换路线" | **已做**，v0.7.0：`record-route` / `route-status` / `commander.tick` 的 `ROUTE_EXHAUSTED` 闸门 |

**排序理由**：①②④ 都能在本机用现有数据验证；③ 的数据在，读它要先决定代价，所以它排在最后，而不是因为不重要。

其中 **④ 最接近用户说的"鲶鱼"**：鲶鱼的作用不是提出更好的方案，是**在别人卡住时把水搅动**。可执行的版本是——同一个 `blocking_check` + 同一个 `why_not` 连续三次，就**禁止**再派同一个 Agent 走同一条路，必须换通道或换人。这不需要模型判断，只需要计数。

---

## 6. 商业化分发的三个硬约束（现在写下来，免得以后自我说服）

1. **`UNVERIFIED` 不能变成营销里的"成功"**。一旦对外承诺"全自动投递成功"，退出码 3 会被改成 0，整个证据链就没了。**产品文案必须能容纳"我们不知道"。**
2. **能力矩阵不能把"装着"说成"能用"**。`available` 和 `exercised` 分开是这条的产品化版本。客户机器上 8 项里 6 项依赖用户自己装的 PowerToys——这不是缺点，**但必须明说**。
3. **不能卖"替代人类工程师"，只能卖"人类工程师不必居中点击"**。前者是承诺，后者是事实。本项目所有真实验收都是六轮"发单 → 读回执 → 只修一个卡点"换来的，这个节奏不能包装成"一键"。

---

## 7. 本轮之后最该做的三件事

1. ~~**`aep do self-check`**（§2.6）——把"新机安装即用"从承诺变成可测。~~ **已做（v0.6.98）**，0.05 s。
2. ~~**`--reviewer-kind`**（§2.1）——让 `scripted` 和真实复核在流水线记录里长得不一样。~~ **已做（v0.6.99）**。
3. **`why_not` 指纹 + 连续三次换路**（§5④）——最便宜的鲶鱼，不需要模型、不需要额度、当天能验证。

三件都不需要新架构，都是在已有的信封、账本、计数上加一列。做完第一件之后，剩下两件各自都还能再拆成"只改一列"的一轮。
