# anthropics 与 divemakeup v0.5.2 可吸收能力评估（2026-12-19）

用户给出两个调研对象，问「有没有可吸收的项目能力」：

- <https://github.com/anthropics>（Anthropic 官方 GitHub 组织）
- <https://github.com/web-casa/divemakeup/releases/tag/v0.5.2>

本文按既有吸收文档的格式（`docs/coordination/THIRD_PARTY_CAPABILITY_ABSORPTION_20261102.zh-CN.md`）写：**它是什么 → AEP 已经有什么 → 差距是什么 → 决定**。决定只有「融入」（有代码/测试）或「不融入」（写明理由）。

## 0. 结论先行

### 本次融入两项（小、可验证、不造第二套标准）

| # | 来源 | 能力 | 落地 | 验证 |
| --- | --- | --- | --- | --- |
| 1 | `anthropics/skills` 的 `SKILL.md` 规范（Agent Skills） | YAML frontmatter 携带 `name` + `description` 元数据，宿主先读元数据、按需加载正文（progressive disclosure） | `skill_manifest.render_markdown()` 在生成的 `docs/coordination/SKILL.md` 顶部输出 frontmatter（`name: aep-coordination` + 一句 `description`） | `tests/test_skill_manifest.py` 字节级一致断言 + 清单摘要重生成 |
| 2 | `web-casa/divemakeup` v0.5.2 的 **M1 Read-Only by Default**（默认零写路径，显式 opt-in 才写） | 新命令默认只读/干跑，写操作必须显式开关 | 本次新增的 `coord-feed` 默认只读、`--ack` 是唯一写路径；`coord-migrate` 默认 `DRY_RUN`、`--apply` 是唯一写路径；写入面写进文档与回执（`writes_performed`） | `tests/test_shared_feed.py` 断言 dry-run 零写入、`--apply` 恰好两处写 |

### 明确不融入（本轮）

| 来源 | 能力 | 为什么不做 |
| --- | --- | --- |
| `anthropics/sandbox-runtime` | OS 级文件系统/网络沙箱（`srt`，macOS Seatbelt / Linux bubblewrap） | 平台不覆盖 Windows；AEP 已有 `coordination/windows_job.py` 的 Job Object 进程树约束与 `command_memory`/策略层。再引入一套沙箱会在 Windows 上变成「看起来隔离其实没有」。 |
| `anthropics/honeytokens` | 用金丝雀令牌捕获提示注入导致的数据外泄 | 方向有价值（AEP 明确把网页/消息内容当不可信输入），但需要令牌托管、外泄检测端与误报基线；本轮没有真实威胁样本，先记为候选，不空转代码。 |
| `anthropics/claude-plugins-official`、`knowledge-work-plugins` | 插件市场（`.claude-plugin/marketplace.json`）+ skills/commands/agents 打包 | AEP 的「技能即接口」已经是 `skill_manifest` 从解析器生成 `skill-manifest.json` + `SKILL.md`。再放一份 marketplace 清单就是第二套打包标准；加了 Agent Skills frontmatter 后 `SKILL.md` 已可被 skill-aware 宿主直接加载。 |
| `anthropics/multi-agent-political-economy` | 五个多 Agent 失败实验：公地悲剧、规则增殖、协调失败、搭便车、信息级联 | 实验现象正是 AEP 北极星 R6「独立首答 + 判别实验反从众」与 AP/RP 独立裁定要防的；本轮不新增机制，仅把实验清单作为后续测试设计参考（尤其是信息级联与搭便车场景）。 |
| `divemakeup` 的 `ActionJournal` LIFO undo | 动作日志逆序撤销 | 与 `THIRD_PARTY_CAPABILITY_ABSORPTION_20261102` 对 CLI-Anything undo 的结论一致：已送达的消息/已写入的账本不能撤销；AEP 用 fencing、`UNKNOWN` 与证据裁定处理不可逆外部写。 |
| `divemakeup` 的隔离审批窗口（独立进程 + 读到页底 + 350ms armed click） | 高危动作的物理确认 UI | 桌面审批 UI 是产品形态，不是协议机制；AEP 的显式开关（`--apply`、`--force-takeover`、UAC）与派工契约已覆盖「必须显式确认」。 |
| `divemakeup` 的 Replay Timeline | 可回放审计时间线 | AEP 的 journal + `coord-feed` + `coord-situation` + `runtime-status` 已是可回放时间线，无需单独 UI。 |
| `divemakeup` 的 Privacy & Budget Guardrails（密码管理器自动暂停、Private Mode、spend caps） | 隐私与预算护栏 | 预算/额度路由（v0.7.1）与 `aep do --budget` 已有；「密码管理器自动暂停」绑定其桌面 tutor 场景，AEP 的桌面能力走 UIA/relay 且已有窗口与会话闸门。 |
| `divemakeup` 的 `SessionLedger` / `PoliteScheduler` / `TurnJudge` / `MicArbiter` | 会话账本、礼让调度、回合判定、麦克风仲裁 | AEP 已有 ledger、`wake_defer`、quota 路由、`adjudicate_legion` 与 `quorum`；语义重复，不移植 Go 实现。 |
| `divemakeup` 的 `SanitizedSupportReport`（0600 原子导出） | 脱敏支持报告导出 | 有参考价值（脱敏 + 原子写 + 权限位），但 AEP 的报告/回执已走原子写；脱敏规则需要单独威胁模型，本轮不做。 |

## 1. anthropics/skills：`SKILL.md` 的 frontmatter 与按需加载

### 它是什么

`anthropics/skills` 把 Agent Skills 定义为「一个带 `SKILL.md` 的目录」：`SKILL.md` 顶部是 YAML frontmatter，至少含 `name` 与 `description`；正文写流程与边界，配套脚本/参考资料按需读取。宿主只先读元数据，命中相关任务再加载正文——**渐进披露**（progressive disclosure），避免把整本手册塞进上下文。

### AEP 已经有什么

`coordination/skill_manifest.py` 已经从 `build_parser()` 生成整份命令面：`docs/coordination/skill-manifest.json`（含风险分级、参数、摘要）与 `docs/coordination/SKILL.md`（人读表格）。这是比手写 `SKILL.md` 更强的「不会漂移」版本——`tests/test_skill_manifest.py` 断言提交的 `SKILL.md` 与渲染结果字节一致。

### 差距

生成的 `SKILL.md` 只有正文标题，没有 frontmatter：skill-aware 宿主读不到 `name`/`description`，无法把它当作一个技能按需加载；只能整篇读或整篇不读。

### 决定：融入

`render_markdown()` 在文件最顶部输出：

```yaml
---
name: aep-coordination
description: AEP multi-agent coordination CLI surface: run and take over tasks, read the shared board and feed (user instructions, model replies, announcements, rooms), and inspect the generated command manifest.
---
```

正文结构不变，`tests/test_skill_manifest.py` 的字节一致测试自动守住生成物与渲染器同步；清单摘要因正文未变而保持由命令面决定（重生成后核对）。

## 2. divemakeup v0.5.2：M1 Read-Only by Default

### 它是什么

`web-casa/divemakeup` v0.5.2（Go + MyGo Native GPU，Apache-2.0，约 828 星）是一个跨平台（macOS 14+ / Windows 10–11 / Linux Wayland & X11）的实时语音 + 屏幕标注桌面 tutor / Computer Use companion。它最值得协议类项目借鉴的不是 UI，而是安全边界：

- **M1 Read-Only by Default**：默认不链接任何 OS 写包，只观察；写操作必须显式 opt-in（M1.5），并配 S01–S32 安全矩阵与 `window_close` 硬底线；
- **Observe-First guard**：动作前先观察，越界前可抢占停止（<15 ms）；
- **MCP 2.0**（stdio + loopback HTTP/SSE）、隔离审批窗口、Replay Timeline、Privacy & Budget Guardrails 等。

### AEP 已经有什么

- `skill_manifest` 的风险分级（`read-only` / `mutating` / `irreversible`）与 `NEVER_READ_ONLY` 名单：未知命令默认按 `mutating`，测试只守「会写的命令不能标成只读」这个有代价的方向；
- 大量命令默认干跑、显式 `--apply` 才写（`workspace-init` 系列、`coord-improvement` 等）；
- `coord-situation` / `coord-inbox` / `coord-feed` 的「先看后做」顺序与 `aep do` 的账本/心跳/fencing。

### 差距

新增命令容易把「读」与「写」混在一个默认动作里；本次两个新命令正好需要把这条规则写死并测试：

- `coord-feed`：默认只读；`--ack` 是唯一写路径（推进 journal + 房间游标）；
- `coord-migrate`：默认 `DRY_RUN`（零写入，只输出花名册与下一步命令）；`--apply` 是唯一写路径，且 `writes_performed` 如实报告（恰好 2：一条通报 + 一份 `shared/enrollment.json`）。

### 决定：融入（规则 + 测试）

不复制 divemakeup 的 Go 代码或 UI；把它「只读默认、显式写、可审计」的边界作为本次新命令的默认设计与测试断言（`tests/test_shared_feed.py` 第 4、6、7 条）。

## 3. 复现与证据

- `anthropics/skills`：<https://github.com/anthropics/skills>（README 与 `spec/`、`template/` 的 `SKILL.md` frontmatter 约定）。
- `anthropics` 组织仓库清单（2026-12-19 查询）：`skills`（约 20.9 万星）、`claude-code`（约 16 万星）、`claude-plugins-official`（约 5 万星）、`knowledge-work-plugins`（约 3.8 万星）、`sandbox-runtime`（约 7.5 千星）、`honeytokens`、`multi-agent-political-economy`、`launch-your-agent`、`claude-cookbooks`、`claude-quickstarts`、`courses` 等。
- `web-casa/divemakeup` v0.5.2：<https://github.com/web-casa/divemakeup/releases/tag/v0.5.2> 与仓库 README / `docs/adr/0002-m1-readonly-boundaries.md`。
- 本轮落地代码：`coordination/shared_feed.py`、`coordination/skill_manifest.py`、`cli.py`（`coord-feed`、`coord-migrate`）、`runtime/situation.py`；文档 `docs/coordination/SHARED_FEED_AND_MIGRATION_20261219.zh-CN.md`。
