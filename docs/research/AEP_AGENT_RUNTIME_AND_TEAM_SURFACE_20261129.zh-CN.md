# AEP 执行面与团队面选型：PraisonAI / LobeHub（2026-11-29）

本文回答两件事：

1. AEP 要不要一个“不依赖 GUI 客户端”的 agent 执行器，它该接在哪一层；
2. AEP 的人机面（任务板、技能店、额度、审批、评估）该不该照 LobeHub 做，以及许可证允许做到什么程度。

调研时点：2026-11-29。证据分两级：`[源码证据]` 表示来自仓库文件或 GitHub API 的可复核事实；`[推断]` 表示基于这些事实的判断，未在本机运行验证。

## 结论先行

- **PraisonAI 值得接，但只作为可替换的本地 agent runner，接在 `coord-unattended` 的 `argv` 后面。** AEP 内核不导入它，不把它的会话、审批或“完成”当成 AEP 证据。这样无人值守队列就从“只能跑确定性命令”升级为“能跑带工具循环的 agent 任务”，同时保持 `external_runner` 的哈希回执和进程边界。
- **LobeHub 只做形态参考，不做源码复用。** 它的许可证是 LobeHub Community License（Apache-2.0 加附加条件），基于它开发并分发衍生作品需要商业许可；AEP 不引入其代码，只借鉴 Agent Package、任务板、技能店、额度日历、审批收件箱、per-agent eval 这六个产品形态。
- **两者都不能替换 AEP 的心脏或证据链。** AEP 已有的 lease、dispatch gate、ACK 分层、快照接管比这两个项目更严；缺的是执行面的“手”和人机面的“眼”，不是又一套编排内核。

## 一、事实底稿

| 项 | PraisonAI | LobeHub |
|---|---|---|
| 仓库 | `MervinPraison/PraisonAI` | `lobehub/lobehub` |
| 定位（上游自述） | 可完全离线运行的 Python agent 框架 | 给团队聊天加“超级 Agent”的产品 |
| 语言 | Python | TypeScript / Next.js |
| 许可 | MIT（GitHub API，2026-11-29） | LobeHub Community License（Apache-2.0 + 附加条件） |
| 版本锚点 | release `v4.8.3`，2026-11-28T14:20:20Z；head `c015eed7` | release `v2.3.6`，2026-11-24T12:54:17Z；head `b82cd247` |
| 规模信号 | 9.7k stars / 1.6k forks / 600+ releases per year | 86k stars / 16k forks |
| Topics | multi-agent, offline, private-ai, regulated-industries | agent-collaboration, agent-harness, mcp, skills, task-management, proactive-agent |

许可证原文要点（LobeHub）：商用可以作为前后端服务使用而不修改源码；**开发并分发基于它的衍生作品需要向厂商取得商业许可**。因此 AEP 里只能出现“受其启发的界面与数据模型”，不能出现它的代码、样式文件或组件。

PraisonAI 的 MIT 允许本地研究、依赖引入和适配层；但可选 extras、bot gateway、sandbox、云 provider 各自带依赖与网络路径，安装前仍要冻结依赖清单和 NOTICE。

## 二、PraisonAI 的能力地图（源码级）

`src/praisonai-agents/praisonaiagents/` 的模块清单本身就是能力声明 `[源码证据]`：

```text
agent/ agents/ process/ task/            # Agent、Team、AgentFlow
memory/ knowledge/ rag/ embedding/       # 记忆与检索
tools/ toolsets.py mcp/ skills/          # 工具、MCP、技能
approval/ permissions/ guardrails/       # 审批、权限、护栏
checkpoints/ snapshot/ session/          # 检查点与会话状态
kanban/ planning/ background/ scheduler/ # 任务板、计划、后台、调度
sandbox/ runtime/ workspace/             # 沙箱与运行环境
eval/ obs/ trace/ audit/                 # 评估、可观测、审计
```

三个对 AEP 直接有用的机制：

1. **AgentFlow**：`process/process.py` 提供 `workflow()` / `sequential()` / `hierarchical()`，内部有 `_resolve_when_routing()`、循环子任务和迭代上限 `[源码证据]`。它解决的是“把一件复杂工作拆成有依赖的步骤并逐段推进”，正好对应 AEP 本地队列目前只有单条 `argv` 的短板。
2. **技能管理**：`skills/manager.py` 的 `SkillManager` 已有 `discover()`、`reload()`、`bundles()`、`resolve()`、`add_skill_by_name()`，把技能发现、包组合、变更检测和能力校验分开了 `[源码证据]`。AEP 的 `skill_manifest.py` 目前只做 CLI 面清单，两者可以对齐，而不是重写。
3. **审批与检查点**：`approval/{registry,backends,protocols}.py` 与 `checkpoints/` 表明危险工具调用前可以挂审批后端、任务可以存检查点 `[源码证据]`。这对“夜间无人值守”很关键：agent 可以停在需要人拍板的动作前，而不是一路执行到底。

必须看清的边界：

- 它的 AgentFlow“完成”是框架状态，不是 AEP 的任务完成。AEP 的完成仍由 `coord-unattended` 的状态机 + 声明输出的 size/SHA256 决定。
- 它的审批允许不等于用户授权。AEP 的 lease、`coord-policy` dry-run、dispatch gate 仍是唯一授权路径。
- 它没有 UIA/CDP 原会话控制，无法产出 `MESSAGE_VISIBLE` 或 `AGENT_ACK`；它只能作为“本地执行者”，不能作为“派工送达者”。

## 三、LobeHub 的产品形态（只做参考）

`src/features/` 下与团队协作直接相关的模块 `[源码证据]`：

| 模块 | 形态 | 对 AEP 的启发 |
|---|---|---|
| `AgentProfileCard` / `AgentSetting` / `AgentVisibility` | Agent 有档案、可见性、权限 | AEP 的 `client_registry` + `role_contract` 需要一个可读的 Agent 档案页 |
| `AgentSkillStore` / `AgentSkillDetail` / `AgentSkillModal` | 技能店：浏览、安装、查看详情 | 把 `skills/aep-*` 从仓库目录升级为可检索的技能目录 |
| `AgentTaskManager` / `AgentTasks` / `TaskDock` | 任务分配与看板 | 对应 `mission_graph` + `unattended_queue` 的人读视图 |
| `AgentQuotaCalendar` | 额度日历与历史 | 对应 `HANDOFF_UNDER_QUOTA` 的可视化 |
| `AgentPermission` / `GlobalApprovalNotification` | 权限与全局审批提醒 | 对应 `policy_executor` + dispatch gate 的待办收件箱 |
| `AgentEval` / `LobeBench` | 按 Agent 的评测与基准 | AEP 的 `loop_verdict`、`improvement_acceptance` 缺一个 per-agent 回放集 |
| `HeteroSessionImport` | 导入其他 agent 工具的会话 | 对应 `transcript_bus` 的外部会话接入 |
| `AgentAutomations` | 定时/触发自动化 | 对应 `coordinator_tick` / `nightly_loop` |
| `ChiefAgent` / `HomeTeamBoard` | 指挥官视图与团队看板 | 对应 AEP 的 coordinator 视角 |

这些是**产品形态**，不是要搬的代码。AEP 已有对应的后端概念，缺的是把它们组织成一个人能一眼看懂的面；先做只读投影，再谈写入。

## 四、和 AEP 现状的差距对照

| 层 | AEP 现状 | 这两个项目能给什么 | 决策 |
|---|---|---|---|
| 心脏：调度与账本 | `federation/engine.py`、快照、接管、事件账本；已有测试 | PraisonAI 的 AgentFlow 只是更轻的 DAG 表达 | 不替换；只在 runner 内部使用 |
| 手：桌面与会话 | UIA/CDP/MCP provider、原会话唤醒、ACK 分层 | 两者都没有原会话控制 | 不采纳 |
| 脚：本地执行 | `coord-unattended` 只跑确定性 `argv`；`external_runner` 已有哈希回执 | PraisonAI 提供工具循环、记忆、检查点、审批 | **采纳为可选 runner** |
| 协议：A2A/多机 | `federation/a2a.py` 存在，生产验收仍未完成 | PraisonAI 的 MCP server 可作为窄接口 | 仅参考 |
| 人机面 | `realtime_dashboard.html` 是运行态看板，不是任务/技能/额度面 | LobeHub 的九类模块给出完整形态 | **借鉴形态，不搬代码** |
| 评估 | `improvement_acceptance`、`loop_verdict` 偏流程 | LobeHub 的 per-agent eval + benchmark | 借鉴数据模型 |

一句话：**AEP 的短板不是“再多一个会规划的聊天框”，而是“没人看着的时候，谁真的把活干完，并且留下可复核的产物”。**

## 五、执行器接入设计（R0–R5）

核心决定：**PraisonAI 只出现在 runner 进程里，不出现在 AEP 内核里。** AEP 侧的调用形态仍然是一条普通 `argv`：

```json
{
  "task_id": "QC-NIGHTLY-20261130",
  "workspace": "D:/ShortDramas/order37",
  "argv": [
    "K:/PythonProjects5/aep-agent-runtime/.venv/Scripts/python.exe",
    "scripts/aep_agent_runner.py",
    "--task", "tasks/qc-nightly.json"
  ],
  "expected_outputs": ["reports/qc-20261130.json", "reports/qc-20261130.md"],
  "timeout_seconds": 3600,
  "created_by": "qoder"
}
```

`aep_agent_runner.py` 的职责只有一个：读任务清单，在 workspace 内跑一次 agent 循环，把声明产物写到磁盘，然后退出。它不写 AEP 账本、不申请 lease、不发消息。

| 阶段 | 做什么 | 通过条件 | 明确不做 |
|---|---|---|---|
| R0 来源冻结 | 锁定 `praisonaiagents` 版本、wheel 哈希、依赖清单、许可与 NOTICE | 依赖清单可复算；无网络安装可完成 | 不装进 AEP 生产运行时 |
| R1 离线 probe | 冻结 venv 安装；断网 import；记录版本、模块表、许可 | 无网络 import 成功；receipt 落盘 | 不接真实会话 |
| R2 runner 骨架 | 读清单、校验输出路径、provider 缺失时非零退出且不写半成品 | 三条负例全部按预期失败 | 不接模型 |
| R3 单任务 | 一个只读型工厂任务（如 QC 报告）跑通 | `coord-unattended` 状态 `SUCCEEDED`，输出 size/SHA256 匹配 | 不写业务源文件 |
| R4 审批闸 | 有写动作的任务必须停在审批前 | 审批未批时无写副作用 | 不让框架审批替代 AEP 授权 |
| R5 常规化 | 进入夜间 tick，失败可 requeue（显式 actor/reason） | 连续 N 晚无静默重放 | 不做无人确认的删除/上传/发布 |

`coord-providers` 的晋级证据键已经存在，登记行必须按它填：`probe_command/probe_at/probe_result` → `session_event_id/session_receipt/session_at` → `task_id/task_receipt/task_outcome`。没有证据就停在 `candidate`。

## 六、团队面借鉴（T0–T2）

| 阶段 | 交付 | 验收 |
|---|---|---|
| T0 只读投影 | 从 `mission_graph` + `unattended_queue` + `capability_roster` 生成一张任务板 JSON | 不改任何状态；刷新可复现 |
| T1 待办收件箱 | 把 `coord-policy` 拒绝项、审批等待、租约冲突汇总成一张待办 | 每项带证据路径与事件 ID |
| T2 技能目录 | 把 `skills/aep-*` 的 frontmatter 抽成可检索目录 | 技能名、触发条件、依赖、验收可查 |

先做只读，是因为 AEP 的写入路径已经有 lease 和 gate；在没有证据链的界面上加写按钮，等于绕过现有门禁。

## 七、对影视工厂的第一批任务（可直接排队）

1. **夜间 QC 报告**：读镜头清单 → 调 `delivery_qc.py` / `check_continuity.py` → 产出 `reports/qc-<date>.json` 与摘要。全程只读业务文件，输出在 `reports/`。
2. **资产元数据补全**：扫描关键帧与视频目录 → 生成/补全 `assets/manifest.csv`（镜头号、尺寸、时长、SHA256）。只写清单，不改素材。
3. **跨集一致性差异报告**：读 `ep02.yaml`、`contracts.yaml` 与剧本文本 → 输出差异清单（角色、道具、服装、编号）。只出报告，不改设定。

这三类任务的共同点：**输入明确、输出可校验、失败无破坏性**，适合作为 R3 的第一批真实负载。

## 八、明确不采纳

- 不用 PraisonAI 的 Team/AgentFlow 替换 AEP 的 federation DAG。两套 DAG 并存会产生第二个事实源。
- 不把 PraisonAI 的审批、检查点或“任务完成”写成 AEP 证据。
- 不把 LobeHub 的代码、组件、样式或数据库 schema 复制进 AEP；许可证不允许，且技术栈不匹配。
- 不为了“看起来完整”而先做写入型界面；AEP 的写路径必须继续走 lease + gate。
- 不在本轮安装任何依赖；R0/R1 需要用户明确许可后才执行。

## 九、复现与下一步

```powershell
# 只读：确认执行层已登记
aep --coord-root coordination coord-providers list --layer agent_runtime

# 只读：查看目录策略
aep --coord-root coordination coord-providers history --id praisonai
```

下一步顺序：R0 冻结依赖与许可 → R1 离线 probe → R2 runner 骨架 → R3 第一个 QC 任务。任何一步失败都停在原地，不用“再装一个版本试试”绕过证据。

本文只评估执行面与团队面；规划器是否引入、以什么粒度引入，另行记录，不与本文的 runner 决策混在一起。