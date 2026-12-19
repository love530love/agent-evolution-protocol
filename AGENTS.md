# Agent Evolution Protocol 本地协作入口

- 接力开工前用 `coord-improvement policy` 查看模式；enforced 模式晋级必须持有效 token，旧 advance 也不能省略。模式切换需显式 actor/note，不能为图省事静默降级。该模式不代替身份认证或用户授权。

- 执行与自进化遵守 `docs/EVOLUTION_EXECUTION_PACT.zh-CN.md` v1.0。用 `coord-improvement propose|status|advance` 记录改进候选、验证、独立复核、试运行与回滚；采纳记录不代表实际部署或权限授予。

- 总体系为“红皇后—鲶鱼—创造性破坏”，先按 `docs/SYSTEM_OVERVIEW.zh-CN.md` 理解工作流与能力状态。复杂任务可用 `coord-reasoning create|status` 冻结任务契约；其中的授权与预算是声明，执行仍检查现有权限、租约与验收。

- 北极星与无人值守需求见 `docs/coordination/NORTH_STAR_UNATTENDED_MULTI_VENDOR_20261218.zh-CN.md`（R1–R10）：跨厂商 CLI 优先、额度耗尽自动补位、只认证据不认自报、独立首答与判别实验反从众、默认允许多开 subagent、接管须 fencing 旧执行者。派工与复核按此执行；不确定状态（`UNKNOWN`/未查成/`unverifiable`）显式入账，不得当失败吞掉。

- 自治角色、干预及积分从 `docs/coordination/EXPERT_EVOLUTION_REVIEW_20261015.md` 接入：先发现角色契约，贡献须独立裁定后计入 AP/RP；身份声明不是认证，评审完成不直接授权上传。

- 派工默认允许客户端在本会话内多开 subagent 并行执行，无需逐次申请（派工单写明单线程时除外）；subagent 不持有 AEP 身份，不得 claim、签 ACK 或对外发消息，主会话复核全部产物并负全责。发单方按客户端实际能力倾向分配任务，同题竞争须在派工单写明裁决与汇总规则。
- Sub-Agent 裂变契约（默认，`subagent_fanout`）：非平凡任务或交接简报带 `subagent_fanout.required = true`（鲶鱼证伪挑战、创造性破坏后的重构派单）时，先在自身会话沙盒内按 `implementer`（主实现）/ `verifier`（边界与回归测试）/ `self_critic`（独立自我证伪）拆分并行；每个 subagent 至少交一份可复现的最小证据（命令输出 / 测试结果 / diff）后才允许主会话对外提交收敛后的 `agent_result`。subagent 不持有 AEP 身份、不得 claim/签 ACK/对外发消息；细节见 `docs/coordination/SUPERVISOR_FANOUT_FEDERATION_20261224.zh-CN.md`。

- Windows 默认用 PowerShell 7 (`pwsh.exe`)；只有已证实的不兼容调用才隔离使用 Windows PowerShell 5.1。
- 首次在本机执行命令或遇到报错，先读 `docs/coordination/COMMAND_MEMORY.md` 并查询同类经验；有新坑请记录失败命令、退出码、真实错误和成功修复证据。
- Windows 编译/长路径先读 `docs/coordination/WINDOWS_BUILD_KNOWLEDGE.md`；长路径优先用受控 `subst` 短盘符映射，不覆盖现有盘符。
- 浏览器任务先读 `docs/coordination/BROWSER_CAPABILITY_ROUTING.md`：本 Agent 已验收内置浏览器优先，能力不足再使用 AI Browser Bridge。
- 不从聊天报告推断命令已验证；不把窗口聚焦、信箱投递当作对方 ACK；不确定的外部写操作先只读核查，禁止盲目重试。
- 开工先读信箱（硬规则）：开始任何任务前先运行 `aep coord-inbox --agent <your_agent_name> --ack` 读完并逐封回执（`--check` 有未读时退出码 3，可直接用于脚本门禁）。派工/唤醒文本已内联未读信件：CLI 任务逐封写 `ACK <信件id> | <处置>`，桌面派工先跑上述命令。未 ACK 的未读信件会让 `aep do` 验收判失败（`mail.ack` evidence 记 `UNVERIFIED`），不得静默通过；详见 `docs/coordination/MAILBOX_CLOSED_LOOP_20261218.zh-CN.md`。
- 即时沟通优先（硬规则）：需要对方当场答复时不要只丢信箱，用 `aep coord-live ask --from <你> --to <对方> --topic <T> --text '<问题>'`（对方在线默认等 60s；不在线立即返回 exit 4 并给出 `target` 状态，绝不静默等几天）；需要常驻在线接消息用 `aep coord-live serve --agent <你> --adapter <qodercli|copilot|gemini> --idle-timeout <秒>`；`aep coord-live who` 看谁在线、谁有未读没人听；`aep coord-live wait` 做长轮询。超时或离线要显式升级给人或改派，不得当成已读；详见 `docs/coordination/REALTIME_COMMUNICATION_20261218.zh-CN.md`。
- 接手先看战况（硬规则）：开工前或准备接手前运行 `aep coord-situation --agent <你>`，一次看全 runtime 任务、谁在跑（`working` 心跳）、谁卡住/驱动已死、未读信件、共享房间与在线通道；每条未结任务都带可直接执行的 `aep do --task-id ...` 接手命令（goal/acceptance/criteria/agents/信箱身份从账本还原）。原执行者心跳仍存活时接手会被拒绝，必须显式加 `--force-takeover`，不得静默把活着的 worker fence 掉；`aep do` 执行期间写 `working` 心跳，结束后只清自己的 attempt 行；详见 `docs/coordination/SITUATION_AND_TAKEOVER_20261218.zh-CN.md`。
- 公开讨论用共享房间（硬规则）：多 agent 协商/信息互通走 `aep coord-live room --room <名> --from <你> --text '... @agent'`（正文 `@agent` 点名），读房间 `coord-live room --room <名> --agent <你> --ack` 推进自己的已读游标，`coord-live room` 列出房间与未读；需要对方当场答复仍用 `coord-live ask` 单聊。房间只是沟通面：不投信箱、不唤醒 `wait`、发言不等于 ACK 或验收，结论必须回写账本/任务/信箱；详见 `docs/coordination/GROUP_ROOM_20261219.zh-CN.md`。
- 共享信息流与全员迁移（硬规则）：用户指令（journal `actor=user`）、模型回复（`actor=assistant`）、通报、进度与房间消息统一从 `aep coord-feed --agent <你>` 读取（默认只读，`--ack` 同时推进 journal 游标与各房间游标），`coord-situation` 的战况板已内联最近 feed 与全部已知 agent 花名册（`roster`）。协作区原有 agent 用 `aep coord-migrate` 盘点（默认 dry-run），`--apply` 写 `coordination/shared/enrollment.json` 并在 `agent-legion` 发布一条迁移通报（不发信、不唤醒、不伪造已读）；详见 `docs/coordination/SHARED_FEED_AND_MIGRATION_20261219.zh-CN.md`。
- 涉及已授权发布制品、二进制或运行行为的结论时，按 `docs/coordination/REA_CAPABILITY.md` 选用 REA 并记录证据；普通完整源码问题先用源码工具。不得把静态分析说成已实测，也不得静默自动升级 REA。
- 用户已授权 Agent 在任务需要时主动启动管理员 CMD / PowerShell 7（包括 `Start-Process -Verb RunAs`），不必再为“是否可以发起提权”单独询问。先确认具体命令、目标与副作用，执行后核对进程权限、退出码和业务结果；不得把发起 UAC 当作已提权。此授权不能代替 Windows 的 UAC 批准，也不授权关闭 UAC、绕过安全边界或建立任意命令的无审计管理员后门。无人值守任务优先使用经一次性批准、限定操作和有日志的提升权限入口；入口不存在或 UAC 未批准时如实报告阻塞。
- WSLC 昆仑镜像已于 2026-10-13 复制到普通用户会话；旧记忆中的“必须管理员/普通会话恒为空”仅是迁移前状态。先读 `docs/coordination/REA_WSLC_BRIEFING_20261013.md` 的最新状态并核对 `images/inspect`；不得因空表盲目 `run/pull`，创建时使用 `--pull never`。物理 XPU 与完整编译门尚未验收。
- 紧急跨 Agent 指令按 `docs/coordination/URGENT_DELIVERY.md`：信箱投递、原会话消息可见、Agent ACK、记忆修改是不同证据级别。需即时唤醒时用 `coord-send --dispatch`；失败不得盲目重复发送。
- 本机桌面 MCP 备用能力按 `docs/coordination/DESKTOP_MCP_PROVIDERS.md` 登记与探测，统一入口 `coord-desktop inventory|probe|plan`；工具发现不等于原会话投递。结果不明的输入禁止切换服务重发。

- 身份是精确值，不是前缀或别名：`workbuddyai`（本协作区登记名）、`workbuddy`、`workbuddy3`（国内 WorkBuddy 桌面）、`workbuddy_ai`（WorkBuddyAI.exe）是四个不同的 Agent/信箱。回执与派工按 `coord-status` 的 sessions 全名投递（例如 `coord-send --to workbuddyai`）；`workbuddyai` 是协作身份、不对应桌面窗口，不要把它重定向到另外三个名字。权威定义在 `coordination/agent_identity.py`，说明见 `docs/AGENT_IDENTITY.zh-CN.md`。

<!-- AEP JOIN START -->
# Agent Evolution Protocol

If you are an AI agent opened in this workspace, first read `AEP_JOIN.md` and join the collaboration. Do not create a new session by default; use digest-first handoff, claim before writes, and guided retry after failures. Sub-Agent fan-out (`subagent_fanout`) is the default for non-trivial tasks: split work into `implementer` / `verifier` / `self_critic` inside your own session, require one reproducible proof per subagent, and submit only the converged `agent_result` to the shared bus (subagents hold no AEP identity and never claim, sign ACKs or send messages).
<!-- AEP JOIN END -->
