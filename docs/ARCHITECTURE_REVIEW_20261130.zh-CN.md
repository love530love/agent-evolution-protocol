# 架构评审 — 跨厂商桌面 Agent 军团（v0.6.61）

- 评审人：`kernel`（Lobe AI 会话）
- 日期：2026-11-30
- 范围：`src/agent_evolution_protocol/` 全部四个子包 + `coordination/` 运行时实测
- 方法：源码阅读 + `aep inspect` / `coord-status` / `coord-digest` 实际输出 + 关键模块 docstring 与状态机核对
- 性质：只读评审，未改任何代码或状态

---

## 1. 结论先行

项目当前有**两条互不相通的执行面**：

| 执行面 | 能否无人值守 | 能否驱动 AI Agent |
|---|---|---|
| `unattended_queue` + `external_runner` | **能** | **不能**（只跑 CLI 子进程） |
| `commander` + `uia3` / `cdp_session_delivery` | **不能**（需交互式桌面） | **能**（但无法取得 ACK） |

你的目标是"下班前派任务，第二天早上拿到正确交付"。这个目标需要两者同时为真，**而当前没有任何一条路径同时满足**。

这是整个项目的核心架构缺口，不是某一处 bug。

---

## 2. 我对目标的理解

请确认或纠正：

> 把多个厂商的桌面 AI 客户端（Codex / Claude Code / Qoder / WorkBuddy / 国内客户端 / 浏览器版）当成一支人类团队来调度。人类只下一个任务，系统自己分工、派活、盯进度、汇总交付。某个成员的额度耗尽或掉线，军团自动换人接棒，长程任务不中断。目的是在各自订阅额度内榨出最大智力，避免被单一厂商的限流和涨价卡死。

如果这个理解正确，那么系统的**真正产品价值是"额度聚合与跨厂商套利"**，而不是"多 Agent 协作协议"。这个定位差异决定了后面的所有取舍。

---

## 3. 实测架构

### 3.1 分层（与 `ARCHITECTURE_REVIEW_20261108` 一致，仍然成立）

```
cli.py (4633 行, 100 子命令)
   ├── coordination/  (159 模块) ── 信箱 / claim / ACK / 唤醒 / 桌面驱动 / 送达证据
   ├── federation/    (19 模块) ── Workspace / DAG / 心跳 / 快照 / 接管 / 事件账本
   ├── relay/         (5 模块)  ── duty.py 49KB，中继值守与资源租约
   └── coalition/     (7 模块)  ── planner / dispatch 规划派工
```

依赖方向干净，`foundation/` 作为底座不被反向依赖。这部分结构是健康的。

### 3.2 但运行时能力是分裂的

`unattended_queue.py` 的 docstring 写着：

> *Durable local work for the hours when no agent is online.*

它调的是 `external_runner`——**本机 CLI 子进程**。`external_runner.py` 自己写得很清楚：

> *An external CLI exit is only process evidence. It never becomes an agent ACK.*

也就是说：**夜间可用的那条路，跑不了 AI Agent。**

反过来，`commander` + `uia3` 那条路能驱动桌面 Agent，但 `DESKTOP_RELAY_EXECUTION_NOTICE_20261129` 已经自己指出：Windows 服务在 Session 0 无法可靠操作桌面，必须拆成交互式 Host。而交互式 Host 一旦锁屏就失效。

### 3.3 额度接管路径：演练过，未实证

`diagnosis.py` 的分类表是我见过最扎实的部分之一：

```
QUOTA_SIGNALS = {"quota_exhausted", "credit_exhausted", "usage_limit", "time_limit"}
RULES = {**dict.fromkeys(QUOTA_SIGNALS, ("agent", "provider_limit", "handoff", False)), ...}
```

额度耗尽 → `handoff`，`retryable=False`，不浪费重试预算。正确。

但 `capacity_drill.py` 自己声明：

> *It never touches the live `coordination/` directory, never sends a desktop message, and never fabricates an ACK: the result describes a replayable state-machine drill, not a real cross-vendor agent having accepted work.*

**所以"谁下线了军团另一人接棒"这条承诺，目前只在状态机层面验证过，从未在真实厂商额度耗尽时发生过一次。**

`capacity.py` 的态度同样诚实：

> *...is only evidence that an exhaustion **claim** was made at a time by a named source: it is never proof that quota is intact.*

这种认知上的克制非常罕见，值得保留。但它同时意味着：**系统目前无法知道自己还剩多少额度**。

### 3.4 运行时真相（实测，非推断）

| 指标 | 实测 | 含义 |
|---|---|---|
| 未读消息 | 243 | 只增不减 |
| claims | 35 | 全部过期或无 `expires_at` |
| active_leases | 5 | 5 条全部已过期（最晚 11-28T20:51Z） |
| task_states | 18，其中 stale 12 | 66% 停在 10-28 前后 |
| sticky session | 20 个身份全部为空 | 重启后无法定位原会话 |
| wake_pending | 5 | 最早 2026-10-28，32 天 |
| 事件链完整性 | 有效 | 账本未损坏 |

**账本是健康的，账本里的内容死了。** 这不是存储问题，是闭环没跑通过。

---

## 4. 核心矛盾

系统按**双向协议**设计：`queued → delivered → acknowledged → claimed → running → completed`。

但物理信道是**单向**的：AEP 能往桌面窗口里打字，却只能靠**看屏幕**知道发生了什么。

你自己确认了这一点：20 个 agent 全部不能主动认领、不能主动回复。

由此推出一个必须正视的结论：

> **每一个 `AGENT_ACK` 都是 AEP 自己从像素里推断出来的，不是对方签发的。**

代码里其实承认了这一点——`execution_plane.DeliveryEvidence` 不许跳级，`ack_protocol.py` 区分"看到"和"完成"。但**词汇**没跟上：它仍然叫 ACK，而 ACK 在协议语义里意味着对方确认。这个命名会持续误导所有调用方和未来的贡献者。

**建议：把 `AGENT_ACK` 改名为 `OBSERVED_REPLY`，把 `TASK_RESULT_READBACK` 里"看起来像结果"与"结果可验证"分开。** 改名会强迫每一个调用点重新思考，成本极低，收益极大。

---

## 5. 六个结构性风险

### R1【致命】完成判定依赖像素，而非可验证产物

现在判断任务是否完成的证据链终点是"屏幕上出现了看起来像结果的文字"。

问题是：
- 无法区分"对方在回答我的任务"和"对方在回答别人的问题"
- 无法区分"回答完了"和"还在打字"
- 客户端一改版，判定逻辑全废
- 同一个屏幕文本既是**状态证据**又是**不可信输入**

这是自证循环：系统用不可信信道验证自己的行为。

**这是整个项目最脆弱的一点。**

### R2【致命】无人值守与桌面交互存在物理冲突

UIA 需要未锁屏的交互式会话。Windows 更新会重启，休眠会断网，锁屏会让 UIA 全面失效。

项目里已经有 `AEP_TRAY_AUTOLOGON`、`AEP_TRAY_STA_LAUNCH`、`resident_guardian.py`、`windows_job.py`，说明你踩过这个坑。方向正确，但**这些是补丁，不是架构**。真正的无人值守要在架构层承认："夜间 8 小时里，桌面交互面随时可能整体不可用"，并让长程任务在这种假设下仍能推进。

### R3【高】会话身份无法稳定解析

窗口标题不是会话 ID。用户手动切换一次会话，路由就断。20 个空 `thread_id` 就是这个问题的现状。

`CLIENT_ROUTE_CALIBRATION.md` 已经写了"严格 UIA 前置，不等于送达"，态度是对的，但**校准是每次客户端升级都要重做的税**。

### R4【高】额度是时间窗口资源，但调度器不认这个语义

`capacity.py` 记了 `resets_at`，`diagnosis.py` 把额度耗尽映射为 `handoff`。

但**没有任何东西在额度重置后主动把任务捞回来**。如果 codex 在 22:00 耗尽、02:00 重置，现在的行为大概率是任务被 `handoff` 走，然后……没有然后。

**这才是"额度内最大化调用"真正的技术核心，而它缺失。**

### R5【中】状态没有统一 schema 版本，升级即断线

0.6.57 → 0.6.61 四天五个版本。`federation/store.py` 有 `STATE_SCHEMA = "aep-federation-state-v1"`，但 `coordination/` 下 54 个状态目录没有统一的版本与迁移路径。一旦对外开源，用户升级会静默破坏状态。

### R6【中】运行时目录混装为源码包

`coordination/` 同时是 Python 包目录、状态账本、桌面截图仓库。根目录 112 个文件里 50 个 JSON + 29 个 PNG 是一次性探针残留。含**桌面截图**——如果推公开仓库，可能泄露私人会话。

---

## 6. 建议

### P0 — 决定项目能否兑现承诺

#### 6.1 引入「结果契约」，把完成判定从像素搬到文件系统

这是我认为**如果只能做一件事，就做这一件**的改动。

每个派工单除了"做什么"，必须附带"交付物落在哪"：

```json
{
  "deliverable": {
    "path": "K:\\...\\out\\T-123\\result.md",
    "schema": "markdown-with-frontmatter-v1",
    "required_fields": ["conclusion", "evidence", "confidence"],
    "max_bytes": 200000
  }
}
```

判定逻辑变成：文件存在 → hash 稳定 → 字段齐全 → **完成**。

理由：绝大多数编码型 Agent 最可靠的能力就是**写文件**，而不是"在聊天框里说一句漂亮话"。把验证搬到一个可判定、可复现、与客户端版本无关的信道上，等于绕开了 R1 和 R3。

屏幕仍然可以看，但**只作为辅助信号，不再是完成的唯一依据**。

#### 6.2 执行面分层：CLI-native 优先，UI-only 兜底

把 20 个身份重新分类：

| 类别 | 例子 | 特征 | 无人值守 | 建议定位 |
|---|---|---|---|---|
| CLI-native | Codex CLI、Claude Code、Gemini CLI、aider | 有命令行入口、能写文件 | 稳定 | **长程任务骨架** |
| Hook-native | Codex hooks、Claude Code hooks | 有生命周期事件 | 稳定 | **状态回传** |
| UI-only | WorkBuddy、Qoder、国内客户端聊天窗 | 只有窗口 | 脆弱 | **补充劳动力** |
| Browser | 网页版 | CDP 可注入 | 中等 | 补充劳动力 |

**当前的问题是把 UI-only 当成了主路径。** 建议反过来：长程任务的调度、拆分、汇总跑在 CLI-native 上（这些通常也用同一份订阅额度），UI-only 只承担"必须在那个客户端里做"的部分。

这一条直接服务于你的商业目标，因为 CLI 原生的额度通常与网页/桌面共享。

#### 6.3 把「额度窗口」变成一等公民

新增任务状态：

```
DEFERRED_UNTIL(resets_at)   ← 不是 FAILED，不是 handoff
```

调度循环每分钟检查一次：凡是 `DEFERRED_UNTIL` 且 `resets_at <= now` 的任务，自动回到 `ready`。

这样"耗尽即接管"就变成两条互补路径：
- 有合适继任者 → 立即 `handoff`
- 没有继任者 → `DEFERRED_UNTIL`，等窗口重开自己复活

**这才是"谁下线了也不影响长程任务"的完整实现。** 现在的实现只有前半条。

### P1 — 决定能不能对外发布

#### 6.4 状态 schema 版本化 + 显式迁移

`coordination/` 根加一个 `SCHEMA_VERSION` 文件；每个状态目录带自己的 `schema` 字段；升级时若版本不匹配，拒绝启动并打印迁移命令，而不是静默继续。

#### 6.5 仓库边界清理

- 探针产物迁到 `coordination/_probes/<date>/`，`.gitignore` 覆盖
- 把 `coordination/` 从包目录改成纯状态目录（`src/.../coordination/` 只放代码）
- **29 张桌面截图必须从任何将来公开的分支中剔除**

#### 6.6 修时间判据（见 `KERNEL_JOIN_REPORT_20261130` 的 P0 三条）

`active_leases` 过滤过期、claim 强制 TTL、wake_request 加 `expires_at`。

### P2 — 研究层

#### 6.7 把「22:00 派工 → 08:00 收货」做成可重复的验收用例

现在它是一句愿景。建议做成一个固定 fixture：

- 22:00 注册一个任务，故意让主 executor 的 capacity 记为 `EXHAUSTED`
- 系统应在 30 秒内进入 `handoff` 或 `DEFERRED_UNTIL`
- 次日 08:00 检查交付物文件是否符合 schema
- 全程不锁定桌面、不人工干预

这个用例能通过，项目才算真的成立了。通不过，就说明前面所有协议设计都还停留在纸面。

---

## 7. 我不建议做的

**1. 不要再增加 Agent 身份。** 20 个里能真实工作的不到 5 个。继续加只是放大"名册幻觉"，让 `inspect` 的数字更难看。目标应该是**3 个可靠**，不是 20 个登记。

**2. 不要在 UI 自动化上继续加深投入。** `ui_fallback.py` 91KB、`uia3.py` 59KB、`vision_grounding.py`、坐标兜底——已经到收益递减。投入应该转向 6.1（结果契约）和 6.2（CLI 分层）。

**3. 不要把"观察到的文字"叫作 ACK。** 词汇污染会持续制造错误自信。

**4. 不要为了"完整"而继续写文档。** 263 篇 md 对 204 个 py，新人（含 Agent）已经无法判断该读哪 5 篇。建议做一份 5 篇的"必读路径"，其余标注为归档。

---

## 8. 我认为这套东西值得做

说一句公道话。

额度聚合这个需求是真实的，而且会越来越真实。厂商限流只会更严，不会更松。目前市面上没有成熟的"跨厂商桌面 Agent 军团"产品，因为它难在一个别人不愿意碰的地方：**你必须去驱动一堆没有 API、随时改版、还会锁屏的桌面程序**。

你在 `diagnosis.py`、`capacity.py`、`engine.SAFE_OVERRIDES`、`execution_plane.DeliveryEvidence` 里体现的那种"绝不把推断当证据"的纪律，是这个项目真正的护城河。绝大多数同类项目死在没有这种纪律。

问题不在纪律，在于**这套纪律目前用在了一条注定无法闭合的信道上**。

把验证从屏幕搬到文件，把长程骨架搬到 CLI，把额度窗口变成调度原语——这三件事做完，你那个"下班派活、上班收货"的承诺就从愿景变成可验收的产品。

---

## 附：本次评审未验证的事项

- 未运行测试套件，未确认 232 个测试文件的真实通过率
- 未实测任何桌面客户端的当前可用性（未启动、未投递、未截图）
- 未验证 quota 耗尽在真实厂商处的实际表现（`capacity_drill` 只是状态机演练）
- 未评估 `relay/duty.py`（49KB）的完整逻辑，仅通过 docstring 与调用点推断其职责

以上任一项若要作为结论使用，需单独取证。
