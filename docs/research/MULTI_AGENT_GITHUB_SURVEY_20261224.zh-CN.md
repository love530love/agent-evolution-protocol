# GitHub 多 Agent 协作机制全景调研与 AEP 可引进清单（2026-12-24）

> 通报对象：AEP 全队（`--to all`）。本文件只做只读调研与机制提炼，未安装任何第三方依赖、未接入生产、未向任何 Agent 客户端派发真实动作，也不构成 claim 或授权。
> 数据口径：2026-12-24 通过 GitHub API 以 23 组关键词 + 主题检索采集 **498 个仓库**元数据，并对 25+ 个机制相关仓库读取 README 正文；Star / 最近 push 为当日快照，效果数字若来自项目方自述均明确标注。研究型小仓库（个位数 Star）一律按「思路」收录，不以热度筛选。

---

## 一、总览：协作机制收敛为 12 条主线

| # | 机制主线 | 代表仓库（GitHub `owner/repo`） | 一句话机制 |
|---|---|---|---|
| 1 | 状态图 / 检查点编排 | `langchain-ai/langgraph`、`conductor-oss/conductor`、`open-multi-agent/open-multi-agent` | 节点+边+持久状态，每步可回放、可回滚、可断点续跑 |
| 2 | 角色 / SOP 流水线 | `FoundationAgents/MetaGPT`、`OpenBMB/ChatDev`、`cft0808/edict`、`wanikua/danghuangshang` | 把岗位与制度写成代码，交接结构化文档而非闲聊 |
| 3 | 显式 Handoff / 指挥权转移 | `openai/swarm`、`openai/openai-agents-python`、`langchain-ai/langgraph-swarm-py`、`wang2122/sprix-sage-router` | 控制权与上下文一起转移；可中途 SELF/COLLABORATE/HANDOFF 重路由 |
| 4 | 对话 / 群聊 / 群体拓扑 | `ag2ai/ag2`、`kyegomez/swarms`、`VRSEN/agency-swarm`、`sentient-agi/ROMA`、`SolaceProducts/solace-agent-mesh` | 多代理互怼收敛、60+ 拓扑、递归元智能体、事件驱动 mesh |
| 5 | 跨厂商协议层 | `a2aproject/A2A`、`modelcontextprotocol/modelcontextprotocol`、`agent-network-protocol/AgentNetworkProtocol`、`allenpeng0705/EnvoyMesh`、`google/agentmesh` | Agent Card 发现 + Task 状态机；MCP 连工具，A2A 连智能体 |
| 6 | 共识 / 辩论 / 裁判 | `ruvnet/ruflo`、`0xNyk/council-of-high-intelligence`、`Skytliang/Multi-Agents-Debate`、`lkaesberg/decision-protocols`、`deeplearning-wisc/debate-or-vote`、`facebookresearch/maca` | Raft/BFT/gossip/CRDT、盲审独立立场、固定轮次+裁判、投票 vs 共识 |
| 7 | 独立评审 / 对抗复核 | `dagoSte/squadra`、`google/elephant-goldfish-model`、`0xNyk/council-of-high-intelligence`、`google-research/harness2` | 写者不审、证据绑定精确代码、Propose→Probe→Compose |
| 8 | 黑板 / 共享记忆 / 冲突感知 | `octoryn/octopus-blackboard`、`EverMind-AI/EverOS`、`trailhq/Trail-Code`、`TencentCloud/TencentDB-Agent-Memory`、`akitaonrails/ai-memory`、`rinadelph/Agent-MCP` | 只做共享认知与哈希链审计，不做隐藏编排器 |
| 9 | 租约 / 文件占用 / 确认接力 | `dagoSte/squadra`、`zkwasm/concord-plugin`、`sipyourdrink-ltd/bernstein` | 收件人先确认才开始、claim lease、quorum vote、Ed25519 签收收据 |
| 10 | 身份 / 治理 / 策略执行 | `microsoft/agent-governance-toolkit`、`sipyourdrink-ltd/bernstein`、`GetBindu/Bindu`、`bytebase/bytebase`、`huizhi-ai/AI-IAM` | 零信任身份、声明式规则、权限/配额/支付层、数据库变更治理 |
| 11 | 成本 / 配额 / 模型路由 | `higress-group/higress`、`higress-group/HiRoute`、`musistudio/claude-code-router`、`vllm-project/semantic-router`、`lm-sys/RouteLLM` | 按 token 限流、按轮换模型、凭证池、预算感知与故障转移 |
| 12 | 常驻运行时 / 持久执行 / 自进化 | `loopx-project/loopx`、`paperclipai/paperclip`、`herdrdev/herdr`、`OrchestratorInc/agent-orchestrator`、`EverMind-AI/Raven`、`future-agi/omega`、`google-research/harness2` | 7×24 常驻、可重连会话、Verify Tree、持久化改进库 |

---

## 二、逐类清单与机制要点

### 1. 编排引擎与检查点（图 / 持久状态）

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `langgenius/dify` | 163,652 | 2026-12-24 | 可视化 agentic workflow + RAG + 多模型管理，最大生态平台 |
| `bytedance/deer-flow` | 86,756 | 2026-12-24 | 长程 SuperAgent harness，研究/编码/创作一体 |
| `langchain-ai/langgraph` | 46,737 | 2026-12-22 | 有向图 Node+Edge+Typed State；checkpointer 持久化每次转换，支持回退与断点恢复，原生 interrupt 人在环路 |
| `conductor-oss/conductor` | 32,609 | 2026-12-23 | Netflix 系 durable execution 工作流编排，长时任务与微服务/agent 持久化执行 |
| `open-multi-agent/open-multi-agent` | 7,194 | 2026-12-24 | 自托管 TypeScript 运行时；运行时动态规划 DAG、durable approvals、可验证运行记录、离线仪表盘、零遥测 |
| `wanxingai/LightAgent` | 1,262 | 2026-11-15 | 角色路由 + checkpointed workflow + 持久动态 DAG + 并发 worker + 重启恢复 + verification-gated artifacts |
| `Emiyaaaaa/HiveMind` | 1,057 | 2026-12-23 | Python 优先的**运行时层**（非编排器），在 LangGraph/AutoGen/CrewAI 外层提供 run/step/message 持久化、事件流、cancel/retry/resume |

> 社区对照数据（第三方评测，2026-10，非本调研实测）：同一代码审查流水线，OpenAI SDK 约 180 行 / 34s / 97% 可靠性，LangGraph 310 行 / 38s / 95%，CrewAI 220 行 / 42s / 91%，AutoGen 260 行 / 51s / 88%；每交互 LLM 调用数分别约 1–3 / 1–3 / 3–5 / 4–10。**对话式协商越重，成本与失败率越高。**

### 2. 角色 / SOP / 制度型分工

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `FoundationAgents/MetaGPT` | 71,852 | 2026-01-21（停更风险） | `Code = SOP(Team)`：产品经理→架构师→项目经理→工程师→QA；结构化文档经共享消息池交换；内置预算额度限制，额度耗尽即停（ICLR 2024） |
| `crewAIInc/crewAI` | 62,211 | 2026-12-24 | `Agent(role/goal/backstory)` + `Task` + `Process.sequential / hierarchical`；`allow_delegation` 授权代理间委派；Crew 与 Flow 两层 |
| `OpenBMB/ChatDev` | 35,009 | 2026-11-06 | 虚拟软件公司 + ChatChain：CEO/CTO/程序员/审查者沿可配置阶段推进，设计—编码—评审—测试闭环（v2.2.0） |
| `cft0808/edict` | 17,179 | 2026-09-28 | 三省六部制 12 角色：太子分拣、中书省规划、**门下省审核封驳**、尚书省派发、六部并行执行 + 实时看板；后端纯标准库 |
| `wanikua/danghuangshang` | 2,716 | 2026-05-22 | 明朝内阁制 18+ Agent / 60+ Skill，7×24「AI 朝廷」；与 edict 存在原创性争议（见 README），引用时注明来源 |
| `dabingfy-dot/solo-to-team-skills` | 1,246 | 2026-11-17 | 一人成队：人工主导的多助手分工、复核与交接工具包 |
| `BAIKEMARK/my-agent-team` | 6 | 2026-12-18 | **思路型原案**：`leader` 可读写、`researcher/advisor-a/advisor-b/reviewer` 只读；`/pk` 背靠背双顾问、`/review` 切断前文盲审。AEP v0.7.28 IRAC 已吸收该机制 |

### 3. 显式 Handoff 与执行中途重路由

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `openai/openai-agents-python` | 31,529 | 2026-12-24 | 生产级 handoff（移交控制权并传递上下文）+ guardrails + tracing；Swarm 的正式继任者 |
| `openai/swarm` | 22,363 | 2026-04-15 | 仅 `Agent` 与 `handoff` 两个原语，函数返回另一 Agent 即移交；教育用途、已停更 |
| `langchain-ai/langgraph-swarm-py` | 1,608 | 2026-12-03（已归档） | 图 + handoff 的官方组合范式 |
| `wang2122/sprix-sage-router` | 1,370 | 2026-12-11 | **SAGE (State-Aware Graph Exchange)**：位于 A2A 发现与执行之间，按已完成 DAG 节点、可复用 artifact、部分质量、预算与截止时间，在 `SELF / COLLABORATE / HANDOFF` 三者间做可审计重路由；按「需求条件化信任」而非单一声誉分评估；独立轨迹评估器做反证 |
| `dagoSte/squadra` | 1,053 | 2026-12-20 | `join` 显式移交存在性调用与介绍；`pickup` 读恢复检查与待办邮件；`resume --actor --reason` 保留协调者显式状态变更；未确认不开始 |

> SAGE 对 AEP 的价值最高：AEP 已有 quota_failover + bounded_dispatch，但「交接时已完成工作量如何折算、artifact 可移植性如何计入、SELF/COLLABORATE/HANDOFF 的统一目标函数」尚是空白。

### 4. 群体拓扑 / 元智能体 / 事件 Mesh

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `agentscope-ai/agentscope` | 37,979 | 2026-12-24 | 生产级多智能体框架，ReAct/记忆/规划/A2A，强调可见可信与可观测 |
| `google/adk-python` | 22,807 | 2026-12-24 | 代码优先，内置 `Sequential/Parallel/Loop` 编排，原生 A2A，可部署 Vertex AI Agent Engine |
| `elizaOS/eliza` | 20,009 | 2026-12-24 | personality-driven agentic OS 与 swarm |
| `camel-ai/camel` / `camel-ai/owl` | 18,164 / 20,211 | 2026-12-21 | 角色扮演协作与真实世界任务自动机 |
| `kyegomez/swarms` | 7,484 | 2026-12-23 | 60+ 拓扑（Sequential/Concurrent/Hierarchical/GroupChat/自定义 Social Algorithms）、`SwarmRouter`、`MCPDeployer` |
| `sentient-agi/ROMA` | 5,197 | 2026-02-16 | Recursive Open Meta-Agent，分层递归拆解与组合 |
| `SolaceProducts/solace-agent-mesh` | 4,916 | 2026-12-15 | 事件驱动 agent mesh，全生命周期构建/测试/部署 |
| `ag2ai/ag2` | 5,150 | 2026-12-23 | AutoGen 0.2 社区延续，`ConversableAgent` + `GroupChat(max_round)` |
| `microsoft/autogen`（已归档） | 62,037 | 2026-11-12 | 0.4+ actor 模型进入维护；微软新主推 `microsoft/agent-framework` (MAF 1.0 GA) |
| `VRSEN/agency-swarm` | 4,663 | 2026-12-23 | 基于 OpenAI Agents SDK，自定义「通信流图」控制谁能对谁说话 |
| `JetBrains/koog` | 4,697 | 2026-12-23 | JVM/Kotlin 可预测、容错多 agent 工作流 |
| `HKUDS/ClawTeam` / `HKUDS/AutoSwarm` | 5,566 / 2,786 | 2026-05 / 12-24 | Agent Swarm Intelligence；跨 CLI 上下文打通 |
| `desplega-ai/agent-swarm` | 1,270 | 2026-12-24 | lead 拆解 + Docker 隔离 worker + HTTP 服务发现 + 任务依赖/暂停恢复 + compounding memory + persistent identity |
| `trpc-group/trpc-agent-go` | 1,986 | 2026-12-24 | Go 生态图工作流 + 内置 A2A/MCP |

### 5. 跨厂商协议层

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `a2aproject/A2A` | 27,071 | 2026-12-16 | Linux Foundation A2A Project，Apache-2.0，v1.0（2026-03）；**Agent Card**（`/.well-known/agent-card.json` 能力发现）+ **Task** 状态机（`TASK_STATE_WORKING / INPUT_REQUIRED / COMPLETED`）+ Message/Artifact；`SendMessage` / `SendStreamingMessage` / `GetTask` / `CancelTask` / Push Notification；**不透明执行**、异步优先、模态无关 |
| `modelcontextprotocol/modelcontextprotocol` | 10,001 | 2026-12-23 | JSON-RPC 2.0，Host/Client/Server；Resources/Tools/Prompts；现行规范 2026-07-28 改为无状态、移除初始化握手、新增 `server/discover` 与 MRTR，Tasks 迁为官方扩展 |
| `agent-network-protocol/AgentNetworkProtocol` | 1,506 | 2026-12-17 | 发现、路由、跨网络互操作的开放协议 |
| `allenpeng0705/EnvoyMesh` | 2,867 | 2026-12-22 | 去中心化 P2P（libp2p）+ Ed25519 自主权 DID + 签名信封；桌面全节点、手机瘦客户端，模型密钥与仓库留在本机 |
| `google/agentmesh` | 1,992 | 2026-12-24 | Google Agent Mesh |
| `zkwasm/concord-plugin` | 2 | 2026-12-11 | **思路型**：MCP stdio 客户端接入协作房间，**服务端强制** signal decay、quorum voting、claim lease，E2EE |

> 关键辨析：**MCP 连工具与数据，A2A 连另一个智能体**；IBM 的 Agent Communication Protocol (ACP) 已于 2025-08 并入 A2A 并归档，勿与编辑器侧 Agent Client Protocol 混淆。判据：一次工具调用用 MCP/API 即可；需要对端多轮澄清、长时运行、任务委派才用 A2A。

### 6. 共识 / 辩论 / 裁判

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `ruvnet/ruflo` | 85,105 | 2026-12-24 | Queen-led 层级/mesh/adaptive 拓扑，共识策略含 **Raft / Byzantine / Gossip / CRDT**；27 hooks、100+ 专用 agent、HNSW AgentDB、5 provider failover、`ruflo verify` witness manifest、dual-mode handoff、cost tracker |
| `TauricResearch/TradingAgents` | 127,240 | 2026-12-23 | 多分析师角色辩论决策的金融研究框架（领域化范例） |
| `0xNyk/council-of-high-intelligence` | 5,098 | 2026-12-21 | 固定轮次预算：独立盲分析 → 交叉质询 → 最终立场 → 综合；显式保留**分歧、未决问题、kill criteria、下一步行动**；Full/Quick/Duo 三档 |
| `Skytliang/Multi-Agents-Debate` | 627 | 2025-12-16 | MAD：N 辩手 + 1 裁判；裁判含「辨别模式」与「提取模式」（轮次用尽强制抽取答案），元提示词控制对抗程度与迭代上限（默认 3 轮） |
| `deeplearning-wisc/debate-or-vote` | 97 | 2025-10-15 | NeurIPS 2025 Spotlight：辩论与投票的适用边界 |
| `lkaesberg/decision-protocols` | 11 | 2025-08-19 | ACL 2025 Findings：系统比较 7 种决策协议；**推理任务投票优 13.2%，知识任务共识优 2.8%**；增益主要来自答案多样性（独立起草+有限通信） |
| `facebookresearch/maca` | 9 | 2025-09-30 | 非运行时辩论：用多 agent 辩论的偏好数据做共识对齐训练（MV-KTO/MV-GRPO/MV-SFT） |

### 7. 独立评审 / 证据绑定 / 对抗复核

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `dagoSte/squadra` | 1,053 | 2026-12-20 | **与 AEP 高度同构**：本地共享 registry（纯标准库）；「**谁写谁不审**」；「**证据绑定精确代码**，代码一变证明与评审即失效」；「**收件人确认后才开始任务**」；每窗口 token/模型/任务开销一屏可见；journal 格式版本不兼容时旧客户端**明确报错停机**；`--identity ACTUAL-SESSION --session ACTUAL-SESSION` 实名 |
| `google/elephant-goldfish-model` | 28,160 | 2026-12-22 | 软件设计与评审的 agent 插件 |
| `google-research/harness2` | 33,175 | 2026-11-02 | `Agent = Model + Harness`；任务级 `Propose→Probe→Compose`（用同任务行为对比优化 harness，无需 ground truth）+ harnessing 级持久改进库，权重固定；AEP 已跟踪其思路 |
| `sipyourdrink-ltd/bernstein` | 1,224 | 2026-12-24 | 声明式治理规则 + Git worktree 会话隔离 + **Ed25519 离线签收收据**（`bernstein verify receipt`）；默认禁止从默认分支发起可合并运行 |

### 8. 黑板 / 共享记忆 / 冲突感知

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `TencentCloud/TencentDB-Agent-Memory` | 31,653 | 2026-12-24 | 团队级 agent memory hub，对话/文档/记忆沉淀 |
| `EverMind-AI/EverOS` | 14,164 | 2026-12-24 | 本地优先 Markdown 共享记忆，覆盖 Claude Code/Codex/OpenClaw/Hermes |
| `trailhq/Trail-Code` | 11,875 | 2026-12-24 | 面向编码 agent 团队的单一共享记忆 |
| `akitaonrails/ai-memory` | 17,293 | 2026-12-23 | 跨 CLI 长期记忆与交接 |
| `octoryn/octopus-blackboard` | 8 | 2026-07-15 | **思路型极简范式**：明确「**不是 orchestrator**，不调度、不触发、不替 agent 决策」；只回答 6 个问题（谁在做什么/改了什么/决定了什么/有何证据/未决风险/给谁留话）；append-only timeline **防篡改哈希链**；冲突感知看板、CI APPROVED 门禁、签名会话、git commit 归属 |
| `rinadelph/Agent-MCP` | 1,317 | 2026-03-28 | MCP 多 agent 协作协议：共享上下文知识图谱 + 任务管理与可视化 |
| `mex-memory/mex` | 1,820 | 2026-12-23 | 团队记忆随 Git 仓库分发 |
| `MemTensor/memmy-agent` / `dnote/dnote` | 2,417 / 3,111 | 2026-12-23 / 12-05 | 本地共享记忆中枢 / 人与 agent 共享记忆 |
| `rffanlab/l5mem` | 10 | 2026-12-14 | **思路型**：单文件 Go+SQLite；分重要度与过期周期、`supersede` 保留取代链；内置点名派发队列（**原子领取 + 10 分钟可续租约 + 去重键**），10 万～100 万条压测 p50 9.4ms（项目自述） |

### 9. 租约 / 文件占用 / 送达确认（AEP 最直接对标）

1. **Squadra（1,053★）**：任务开始必须收件人确认；双会话独立 checkout 共享 registry；proof 绑定到产物精确哈希；`join` 转发存在性调用，`pickup` 读恢复检查与待办邮件；dashboard 以平实语言展示待决策项与推荐回答措辞。
2. **Concord MCP（`zkwasm/concord-plugin`，2★）**：把「signal decay（信号衰减）」「quorum vote（法定人数投票）」「claim lease（声明租约）」做成**服务端强制原语**，agent 只能通过类型化工具协调，而非 prompt 胶水；身份保存在项目目录 `.concord/`，`/concord:resume` 验会话后读回私有笔记与任务继续轮询。
3. **Bernstein（1,224★）**：工作批默认分配 Git worktree，命令仍以宿主权限运行（明确披露非强沙箱）；Ed25519 签名运行收据可离线验证；条件依赖 `condition: "status == 'failed'"` 触发修复，`retry.max_attempts` + `until` 约束收敛。

### 10. 身份 / 治理 / 策略执行

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `microsoft/agent-governance-toolkit` | 6,857 | 2026-12-23 | 策略执行、零信任身份、执行沙箱 |
| `GetBindu/Bindu` | 9,896 | 2026-12-20 | agent 身份、通信与支付层 |
| `higress-group/higress` | 10,036 | 2026-12-24 | AI 网关：多模型统一路由、**按 token 的配额与限流**（而非 QPS）、MCP 管理、语义缓存、内容安全、插件热插拔 |
| `sipyourdrink-ltd/bernstein` | 1,224 | 2026-12-24 | 声明式治理规则 + 离线签收收据 + 硬件密钥证据（PIV/FIDO2），明确「token 托管不提升 TRACE 信任等级」 |
| `bytebase/bytebase` | 14,815 | 2026-12-24 | 面向人与 agent 的数据库变更治理与访问控制 |
| `huizhi-ai/AI-IAM` | 910 | 2026-12-23 | 人与 AI Agent 的 OIDC/JWT、RBAC 与网关治理 |
| `agentes-chat/agentes-chat` | 2,459 | 2026-12-24 | 自托管 Slack 替代，人与 AI agent 同群协作 |

### 11. 成本 / 配额 / 按轮换模型

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `musistudio/claude-code-router` | 38,700 | 2026-12-24 | 本地控制平面：供应商配置、**条件路由、凭证池、重试与回退、配额与请求追踪** |
| `vllm-project/semantic-router` | 6,895 | 2026-12-24 | 从分类器演进为「信号-决策」：13 类信号 + 13 种选择算法（`multi_factor` 质量/延迟/成本/负载加权、`automix` 级联+自验证、`elo`、`rl_driven`、`hybrid`），支持 PII/越狱治理型路由；2026 Themis 版加入有状态路由与「选择协作模式而非只选模型」 |
| `higress-group/HiRoute` | 536 | 2026-12-23 | 本地 agent 工作流按轮决策模型；项目方自述同验收标准下成本较全程主力降约 90%，并仅在用户新消息/上下文压缩时切换以保住 prompt cache |
| `lm-sys/RouteLLM` | 5,800 | 2024-08-10（休眠） | 阈值路由在强/弱模型间分配，项目方称 MT Bench 保持 95% GPT-4 性能同时降本至多 85% |
| `Nexting-ai/nexting` | 2,321 | 2026-12-23 | 「不是静态工作流，而是实时 agent 调度」的开源调度器与 MCP server |

### 12. 常驻运行时 / 长程交付 / 自进化

| 仓库 | Stars | 最近 push | 机制要点 |
|---|---:|---|---|
| `paperclipai/paperclip` | 124,097 | 2026-12-24 | 面向真实岗位管理 agent 的开源应用 |
| `multica-ai/multica` | 61,642 | 2026-12-24 | 编码 agent 团队工作区，连接 Antigravity/Claude Code/Codex |
| `herdrdev/herdr` | 56,329 | 2026-12-05 | 编码 agent 常驻终端运行时，可重连会话并暴露编排 API |
| `openai/symphony` | 28,621 | 2026-09-15 | 把项目工作转为隔离的自主实现 run，团队并行管理 |
| `loopx-project/loopx` | 6,893 | 2026-12-24 | 24/7 always-on 控制面；**Verify Tree** 把用户目标连到测试（含「扣了配额但回复丢失」的结算重试用例）；Workbench 支持切换执行器并继承任务与权限、保留草稿 |
| `Tencent/LoopForge` | 7,086 | 2026-12-24 | 自托管编码 agent 交付工作流（CodeBuddy/Codex/Claude Code） |
| `OrchestratorInc/agent-orchestrator` | 16,162 | 2026-12-24 | 桌面端规划、运行并监督 agent 舰队直到合并 PR |
| `NanmiCoder/cc-haha` | 15,920 | 2026-12-23 | 本地优先桌面工作台：多 agent 协作、Git Worktree、Diff、技能市场、Computer Use |
| `mvschwarz/openrig` | 9,169 | 2026-12-24 | 从 Claude Code/Codex/Pi 构建持久团队网络 |
| `EverMind-AI/Raven` | 6,484 | 2026-12-24 | Harness of Harnesses，持久、自进化多 agent super agent |
| `future-agi/omega` | 3,927 | 2026-12-24 | 长运行、自改进自主 agent 框架 |
| `Bitterbot-AI/bitterbot-desktop` | 2,489 | 2026-12-23 | agent mesh，把共享经验转为集体能力 |

---

## 三、思路型 / 研究型 / 方法论仓库（低星但值得看）

| 仓库 | Stars | 思路价值 |
|---|---:|---|
| `octoryn/octopus-blackboard` | 8 | 「被动黑板 + 哈希链审计 + CI 门禁」，拒绝做编排器 |
| `zkwasm/concord-plugin` | 2 | 服务端强制 signal decay / quorum vote / claim lease |
| `rffanlab/l5mem` | 10 | 记忆取代链 + 原子领取 + 可续租约派发队列 |
| `BAIKEMARK/my-agent-team` | 6 | 按流程 5 岗 + 双盲顾问 + 切断前文盲审（已由 AEP v0.7.28 IRAC 吸收） |
| `lkaesberg/decision-protocols` | 11 | ACL 2025：投票 vs 共识的实证边界，推荐按任务类型选择 |
| `facebookresearch/maca` | 9 | 把辩论结果蒸馏进模型权重，而非每次运行时烧 token |
| `deeplearning-wisc/debate-or-vote` | 97 | NeurIPS 2025 Spotlight，辩论/投票的收益条件 |
| `Skytliang/Multi-Agents-Debate` | 627 | 裁判双模式（辨别/提取）+ 轮次上限 |
| `wang2122/sprix-sage-router` | 1,370 | 执行中途 SELF/COLLABORATE/HANDOFF 可审计重路由 |
| `cft0808/edict` / `wanikua/danghuangshang` | 17,179 / 2,716 | 三省六部 / 明朝内阁：制度性「封驳」与分权制衡的古典隐喻 |
| `wquguru/harness-books` | 3,303 | Harness 工程书籍：约束、查询循环、上下文治理与多 agent |
| `bojieli/ai-agent-book` | 62,079 | 《深入理解 AI Agent：设计原理与工程实践》全书与配套代码 |
| `EvoMap/awesome-agent-swarm` | 104 | 多 agent swarm 分类清单（框架/协议/模式/评测） |
| `kyegomez/awesome-multi-agent-papers` | 1,740 | 多 agent 论文合集 |
| `NirDiamant/GenAI_Agents` | 25,382 | 50+ 技术教程与实现 |

---

## 四、映射回 AEP：已具备、可引进、不引进

### 4.1 AEP v0.7.29 已经具备（同类项目中并不常见的强项）

- **身份隔离与证据分级**：`presence` 自报 ≠ 在线证明；信箱投递 ≠ 已读 ≠ ACK ≠ VERIFIED ≠ 官方回表；三层闭环审计互不晋升；`SENDER_SESSION_MISMATCH` / `ACK_SESSION_MISMATCH` 校验。
- **指挥权交接与额度接力**：心跳 PID+`process_started_at` 防复用、quota 信号归一化、幂等 at-most-once dispatch、`ExecutionFenceContext` / `STALE_FENCING_TOKEN`、capability 标签过滤、失败停火、Tailscale 式常驻 + 标准托盘。
- **按流程 5 岗 IRAC**：单写者角色门禁、L2 双盲顾问输入对称隔离、审阅员白名单递归防泄漏、分歧矩阵、TOCTOU 锁内二次校验。
- **只读遥测与 TimesFM 2.5 顾问层**：缺失≠0、迟到不回写、集合分段不插值、HMAC 独立信任根、`ValidatedAdvisory` 冻结类型、无执行权。
- **Windows 桌面手脚**：UIA3 / CDP / OCR / 会话指纹 / 桌面送达回执，项目专用 venv 禁止全局 Python。

> 对照 Squadra / Concord / Harness² 等，AEP 在「凭证级证据链 + 状态事实与投递事实分离 + Windows 原会话执行平面」上明显更靠前；但在「中途重路由的经济性目标函数」「确认后才开始的强协议」「被动黑板哈希链审计」「运行收据签名」上还有明确可引进空间。

### 4.2 可引进清单（按优先级，均须经 IRAC / 独立复核，不直接改生产开关）

| 优先级 | 借鉴来源 | 具体机制 | AEP 落点建议（只做只读/可选） |
|---|---|---|---|
| **P0** | `dagoSte/squadra` | **收件人确认后才开始任务**（confirmed before work starts）；proof 绑定精确产物哈希，产物一变证明即失效 | 为 `coord-relay-drill` / `team_dispatch` 增加 `CONFIRMED_BEFORE_START` 状态与 `artifact_hash` 失效复算；与现有三层闭环审计并轨，不新增锁 |
| **P0** | `zkwasm/concord-plugin` + `rffanlab/l5mem` | claim lease + 原子领取 + 可续租约 + 去重键；signal decay（久未响应信号衰减） | 对照现有 `claim_conflicts.py` / `quota_failover.py`，把「租约过期/信号衰减」明确纳入就绪度排序，避免把陈旧 presence 当可派工 |
| **P0** | `sipyourdrink-ltd/bernstein` | Ed25519 离线签收运行收据 + 签名会话 | 为 `closure_audit` / `ForecastArtifactEnvelope` 提供**非对称签名**的可选信任根，补上 ChatGPT 指出的「HMAC 共享密钥无法防同权限恶意进程」缺口；与现有 HMAC 并存而非替换 |
| **P1** | `wang2122/sprix-sage-router` | `SELF / COLLABORATE / HANDOFF` 统一目标函数 + 已完成节点折算 + artifact 可移植性 + 需求条件化信任 | 在 `bounded_dispatch` 候选排序中增加只读 `continuation_value` 评分；额度耗尽交接时显式记录「已完成进度/可复用产物/切换损耗」，供复盘，不自动决定 |
| **P1** | `octoryn/octopus-blackboard` | 被动共享认知 + append-only 哈希链 timeline + CI APPROVED 门禁 + 6 问看板 | 把 `coord-feed` / `coordination/` 关键事件追加哈希链校验（不替换 state_store 锁），输出「谁在做什么/改了什么/决定什么/证据/未决风险/给谁留话」只读视图 |
| **P1** | `dagoSte/squadra` | journal 格式版本不兼容时旧客户端明确停机、升级前 `squadra save` | 为 AEP coordination schema 增加 `SCHEMA_COMPATIBILITY` 显式拒绝与快照备份命令，防跨版本误读 |
| **P2** | `0xNyk/council-of-high-intelligence` + `lkaesberg/decision-protocols` | 分歧保留 + kill criteria + 按任务类型选投票/共识 | 扩展 IRAC 分歧矩阵：推理类任务增加结构化投票栏，知识类走共识；保留未决问题与终止条件 |
| **P2** | `higress-group/HiRoute` + `vllm-project/semantic-router` | 按轮模型切换 + 保住 prompt cache + 信号-决策框架 | 与本地 Qwen3-0.6B advisory 及 quota_failover 对照，设计「低负载用弱模型、置信度不足再升级」的只读路由建议；不自动改运行模型 |
| **P2** | `loopx-project/loopx` | Verify Tree：把用户目标连到测试，含「扣配额但回复丢失」的结算重试 | 为 AEP 积分/额度受限场景增加「OUTCOME_UNKNOWN 结算核对」只读检查项 |
| **P2** | `google-research/harness2` | 任务级 `Propose→Probe→Compose` + harnessing 级持久改进库 | 已在 v0.7.27~v0.7.29 吸收其思想；后续可把「改进提案→探针→组合」固化为 `coord-improvement` 的显式三阶段报告 |

### 4.3 明确不引进（及理由）

- **不替换 AEP 控制面为 LangGraph / CrewAI / AutoGen / Dify**：它们是单进程/同信任域框架，缺 AEP 的跨厂商身份认证、原会话送达证明、Windows 桌面执行平面与证据分级；引入等于回退到「同进程内编排」。
- **不把自由群聊/无界辩论当决策机制**：`decision-protocols` 与 2026-10 框架对照均显示对话协商越重，token 成本与失败率越高；AEP 已采用固定输入白名单 + 有界轮次 + 分歧保留。
- **不把 A2A/MCP 当身份认证或闭环证明**：A2A 的「不透明执行」与 Agent Card 是互操作层，不证明「真的送达并已被对方模型处理」；AEP 的三层闭环审计不可被协议握手替代。
- **不引入 TimesFM 3.0 非商用权重、不以预测结果驱动执行**：已在 v0.7.29 双方裁定中固定为许可硬闸与永久 NO-GO / NO_EXECUTOR_COUPLING。
- **不引入 P2P/libp2p 去中心化网络（EnvoyMesh）作为核心总线**：AEP 当前是本机多厂商 CLI 协作，中心化本地协调根 + 哈希链审计更简单可证；P2P 仅作为未来跨机部署备选思路。
- **不引入古代官制/角色数量堆叠（edict 12 角色、danghuangshang 18+ 角色）**：角色越多，单写者门禁、上下文传递与额度消耗越难收敛；AEP 已确定按流程 5 岗而非按工种扩编。

---

## 五、横向趋势与对 AEP 的判断

1. **机制在收敛而非发散**：顺序交接、层级委派、辩论-共识、批评-审查者、黑板五种模式覆盖绝大多数项目；新项目差异主要在「谁调度」（明式编排 vs 被动黑板）与「状态放哪」（checkpointer / 共享消息池 / 黑板 / worktree）。
2. **2026 年的爆发点是「多 CLI 原会话协作层」**：Squadra、Multica、Paperclip、LoopX、OpenRig、Symphony、LoopForge、Orkas 等一大批高星项目都在解决「把 Claude Code / Codex / Cursor / Copilot 当一支队伍管」，与 AEP 定位正面重合；它们普遍采用「共享 registry + 独立 checkout + 证据/审查 + token 视图」四件套。AEP 的差异化必须继续押在**可证伪的证据链、身份隔离、跨厂商接力与 Windows 执行平面**，而不是再做一个看板。
3. **成本压力正在反向塑造协作结构**：从「多 agent 自由对话」转向「显式 handoff + 按轮换模型 + 级联升级」；AEP 的本地 Qwen3-0.6B advisory 与 v0.7.29 只读遥测正踩在这条主线上。
4. **「被动黑板」与「经典动态控制器黑板」存在张力**：Octopus/Concord/l5mem 都刻意不做编排器；AEP 已有显式 `coord-*` 编排，因此更适合吸收「哈希链 timeline + 6 问只读视图」，而不宜把调度权交给黑板。
5. **签名与租约是下一个安全分水岭**：Bernstein 的 Ed25519 运行收据、Concord 的服务端 claim lease、Squadra 的 proof 绑定精确代码，恰好补上 AEP 当前 HMAC 共享密钥与 presence 时效的剩余边界。

---

## 六、口径与局限

- Star / 最近 push 为 **2026-12-24 GitHub API 快照**，可能随时间变化；`microsoft/autogen`、`openai/swarm`、`FoundationAgents/MetaGPT`、`langchain-ai/langgraph-swarm-py`、`lm-sys/RouteLLM` 等已归档或长期停更，表中已标注。
- 部分效果数字（RouteLLM 降本 85%、HiRoute 降本 90%、ruflo 路由准确率 89%、l5mem p50 9.4ms）来自**项目方自述或第三方对比文章**，本调研未 clone、未运行、未独立复算，禁止在 AEP 发版说明中当作实测结论引用。
- README 归纳以机制描述为准，未对全部 498 个仓库做源码级审计；「可引进清单」是候选提案，落地前须逐项经 IRAC 与独立复核。
- 检索过程中发现与本项目主题无关的政治宣传仓库，已按纪律排除，不纳入清单。

## 附：原始采集数据

- `.tools/gh_multi_agent_survey.json`（498 个仓库的 Star / fork / push / license / topics / 描述快照）
- `.tools/gh_readme_digest.json`（25 个机制型仓库的 README 摘录）
- `.tools/gh_multi_agent_survey.py`、`.tools/gh_readme_digest.py`（可复跑的只读采集脚本）

---

## 七、Google AI Mode × ChatGPT 对 P0 三项的交叉评审裁定（2026-12-25）

同步方式：通过 AI Browser Bridge 将本报告与 P0-1/2/3 的最小落点、边界冲突问题分别发给 Google AI Mode（tab 663203911）与 ChatGPT（tab 663204267）；payload 见 `.tools/google_survey_p0_review.json`、`.tools/chatgpt_survey_p0_review.json`。

### 7.1 共同总裁决

| 项 | Google AI Mode | ChatGPT | 合并结论 |
|---|---|---|---|
| P0-1 收件人确认 + 精确产物哈希 | 条件 GO | 条件 GO | 加**事前**确认门与产物漂移失效复算；不替代事后三方 VERIFIED，不新增独立状态机 |
| P0-2 Lease + Signal Decay | 条件 GO（严禁第二套租约权威） | 条件 GO（只读就绪度与领取状态） | **只做只读评分视图**；ExecutionFenceContext 保持唯一执行写入权威 |
| P0-3 Ed25519 离线签收 | 条件 GO（Windows DPAPI 保护私钥，零新增 C 扩展优先） | 条件 GO（优先只读原型） | HMAC 保留、Ed25519 并存；独立公钥注册表 + 密钥生命周期先于生产接入 |
| 生产执行权 / Fence / 预测 | 保持 v0.7.29 冻结 | 保持冻结 / NO-GO | 三项均不改变现有生产开关、Forecast 权限或 Fence 权威 |
| 不引进清单 6 条 | 全部赞同 | 全部赞同，并补充 1 条 | 补充：**不因引入 Ed25519 就把 AEP 从 L2 应用隔离描述成 OS 级安全隔离** |

双方一致反对把三项打包成一个大型 P0 改造：它们分属**任务授权证据、调度新鲜度、收据来源认证**三个不同安全域，须分别定义契约、测试与编号，分别决定是否进入后续版本。

### 7.2 P0-1 具体边界（事前确认 ≠ VERIFIED）

- 状态链（复用现有 `relay/team_dispatch` 生命周期，不建新状态机）：`ASSIGNED → AWAITING_RECIPIENT_CONFIRMATION → CONFIRMED_BEFORE_START → RUNNING → ARTIFACT_PRODUCED → PROOF_VERIFIED → INDEPENDENT_REVIEW`。
- 确认信必须绑定：`task_id`、`attempt_id`、`dispatch_id`、`assignment_revision`、`recipient_identity`（已注册身份，非裸字符串）、`fencing_token`、`scope_hash`（覆盖任务要求/输入约束/允许修改范围/验收标准/产物类型）、一次性 `confirmation_nonce`、`confirmed_at`、`expires_at`；写入 `confirmations/<task_id>_<attempt_id>.json`（`open("x")` 一次性创建，受现有 `state_store` L3 锁保护），重复同确认返回 `ALREADY_CONFIRMED`，旧 fencing_token 或篡改 `brief_sha256`/`scope_hash` 直接拒绝；在**同一次原子状态转移**内验证 revision / nonce / scope_hash / attempt，消除「验信→改契约→用旧信启动」TOCTOU。
- 产物漂移：VERIFIED 通过后工作区代码再变动 1 字节，证明状态自动翻转为 `PROOF_INVALIDATED_BY_ARTIFACT_DRIFT`（Google 称 `INVALIDATED_BY_ARTIFACT_DRIFT`），强迫重新 Reviewer 盲审；但**不反向删除已发生的确认历史**，仅标记 `CONFIRMATION_VALID_FOR_REVISION_N`。这补上 v0.7.28 `finalize_verdict` 只覆盖「提交瞬间」而未覆盖「过审后、下游消费前」的缺口。
- 必要对抗测试：未确认即提交 `agent_result` 或推进阶段 → `START_NOT_CONFIRMED`；跨任务复制确认信 / 旧 revision / 旧 fence / 重放 nonce → 拒绝；过审后改 1 字节 → 证明失效翻转。

### 7.3 P0-2 具体边界（三概念分离，禁止双租约权威）

Google 给出的红线与 ChatGPT 的概念划分完全一致：

```text
ExecutionFenceContext = 唯一执行写入权威
ClaimLease            = 调度领取状态
SignalDecay           = 就绪度辅助评分
Presence              = 观测事实
```

- `heartbeat stale ≠ Agent 已死亡`；`claim lease expired ≠ 原进程已退出`；`execution fence invalid = 旧执行者不得继续写入`。**明确反对用 Lease 过期推断 Agent 死亡或转移执行权**。
- 正确落点：把 `signal_decay`（心跳年龄 + 最近有效事件响应时间）与 `claim_ttl_remaining` 封装为 `liveness_sentinel.py` / `quota_failover.py` 中的**只读候选排序因子**（Read-Only Readiness Decay Score），低于阈值降级 `DEGRADED_STALE`；不新增写入型 lease 表、不生成另一套可直接写业务状态的 fencing token、`lease_revision` 不得替代 `fencing_token`；不得增加自动重派、自动接管或自动终止进程。
- 必要对抗测试：两节点同为 `ONLINE_IDLE`（A 心跳 55s 前、B 2s 前）→ 稳定优先 B；租约过期但 presence 陈旧 → 既非优先候选，也无法绕过 `ExecutionFenceContext` 写入；Lease 续租不能使已失效 Fence 重新有效。
- ChatGPT 建议：落地前先验证现有 `claim` 机制是否真的缺少租约表达能力，不要因为外部项目有 Lease 就再造一套。

### 7.4 P0-3 具体边界（双层信任，签名 ≠ 事实）

- 信任结构：`Trusted Public Key Registry → Ed25519 Verification → Signed Receipt → HMAC / Hash Integrity → Artifact / Audit Data`。HMAC 保留为内部完整性机制；Ed25519 建立**可区分的签发者身份**（共享 HMAC 无法区分同密钥进程 A/B/C 中谁签发）。**禁止报告自携公钥并用该公钥自证身份**。
- 签名对象 `aep-signed-receipt-v1` 至少绑定：`receipt_id`、`task_id`、`attempt_id`、`run_id`、`event_sequence`、`previous_receipt_hash`、`artifact_hash`、`evidence_hash`、`execution_status`、`signer_identity`、`key_id`、`key_epoch`、`purpose`（如 `CLOSURE_AUDIT`）、`issued_at`、`expires_at`；使用 RFC 8785 JCS 规范化序列化，明确算法版本与用途防跨用途复用。
- Windows 落点（Google）：私钥**绝不放在工作区或 `coordination/` 内**，存 `%LOCALAPPDATA%\aep\keys\` 并用 Windows DPAPI（`crypt32.dll` / `CryptProtectData`，经 `ctypes` 调用、零第三方 C 扩展）加密；公钥登记表可公开置于工作区，带 `key_id` / `status(active|revoked)` / `valid_until`，历史收据保留验签上下文；若未安装 `cryptography` 则维持 `signature_mode="hmac"`，不破坏便携核心零依赖。
- 不可越界声明：有效签名**只提高来源可验证性**，不自动提高内容真实性、事件真实性或 TRACE 等级；硬件密钥保护 ≠ OS 级进程隔离。
- 必要对抗测试：篡改已签收收据或 Envelope 1 bit → `SIGNATURE_INVALID`；`revoked` 的 `key_id` 签发新收据 → 拒绝；工作区与 `coordination/` 任意子目录不存在私钥文件。

### 7.5 建议执行顺序与编号纪律

- **Google 顺序**：先保持 v0.7.29 代码冻结与静默长跑，先闭合长跑暴露的 `DEFECT-AEP-7301/7302/7303` 与 v0.7.28 AT12 / IRAC AT13；再 P0-1 + P0-2；最后 P0-3。
- **ChatGPT 顺序**：P0-1 最小隔离原型 → P0-2 只读观察 → P0-3 离线签名原型；三项分别评审、分别编号、分别决定是否进入后续版本，不合并大版本任务。
- **共识**：不扩大生产执行权限，不打开 TimesFM 生产与预测驱动执行。
- **编号纪律**：新增测试/技术债须独立编号，**不得与 v0.7.28 AT12、v0.7.28 IRAC AT13 或 v0.7.29 Forecast AT13~AT18 混用编号**；不得把一项的闭合证据当作另一项的闭合证据。

### 7.6 证据边界（如实披露）

- ChatGPT 表示直接查看了 Squadra 与 Bernstein 的公开仓库说明/收据验证资料；对 `zkwasm/concord-plugin`、`rffanlab/l5mem` 未取得足以独立核验的源码证据，相关评价以本调研摘要为前提。
- 双方均**未审计 commit `d385844` 或 AEP 当前 `main` 源码**，本轮是架构与安全边界裁定，不构成源码级审计签字、授权或生产变更批准。

### 7.7 长跑缺陷编号释义（Google 回复原文口径）

Google 在建议执行顺序中提到「先闭合长跑暴露的 `DEFECT-AEP-7301/7302/7303`」，对应三个具体稳定性缺陷：

| 编号 | 缺陷 | 性质 |
|---|---|---|
| `DEFECT-AEP-7301` | `coord_supervisor` 退出路径解耦 | 稳定性 / 退出路径 |
| `DEFECT-AEP-7302` | 非关键游标 `LockTimeout` 容错 | 稳定性 / 锁容错 |
| `DEFECT-AEP-7303` | 补齐 `completed_at` 遥测时间戳 | 遥测完整性 |

三项属独立稳定性追踪，与 P0-1/2/3 及 v0.7.28 AT12 / IRAC AT13 均不得混用编号或互相充当闭合证据。

### 7.8 ChatGPT 命名空间测试编号建议

ChatGPT 明确反对使用裸编号 `AT01`、`AT13` 等，建议按安全域使用带命名空间的编号，并在每条测试记录写入 `test_namespace`、`test_id`、`origin_proposal`、`affected_contract`、`related_historical_debt`：

| 提案 | 建议编号段 | 覆盖范围 |
|---|---|---|
| P0-1 确认与产物绑定 | `GOV-SRC-01` ～ `GOV-SRC-09` | Recipient Confirmation / Artifact Invalidation |
| P0-2 Lease 与信号衰减 | `GOV-LEASE-01` ～ `GOV-LEASE-10` | Claim Lease / Signal Decay / Fence Non-Interference |
| P0-3 签名与信任根 | `GOV-SIG-01` ～ `GOV-SIG-12` | Ed25519 / Key Lifecycle / Offline Verification |

互斥声明：`GOV-SRC-*` 不属于 v0.7.28 IRAC AT12/AT13；`GOV-LEASE-*` 不属于 v0.7.29 Forecast AT13～AT18；`GOV-SIG-*` 不替代 Forecast AT25，也不自动关闭 HMAC 生命周期技术债；v0.7.28 IRAC AT02/03/10 的 L2 OS 隔离边界仍独立披露。

ChatGPT 建议的三段式落地顺序：P0-1 只读设计与隔离原型（不接生产派工）→ P0-2 只读 Lease / Signal 观察器（先核查 `claim_conflicts.py` 是否已覆盖原子领取与冲突处理）→ P0-3 `closure_audit` 离线签名原型（软件测试密钥、固定公钥、轮换与撤销实验）→ 三项独立对抗评审，分别决定是否进入后续版本。

### 7.9 闭合回执与双方静默观察裁定（2026-12-25）

向两位 AI 回写 `b40ba06`、`aa0efda` 已推送 `origin/main`、CI 5/5 全绿及全队通报 ID（`20261224T185003878907Z-3b8e1c26`、`20261224T185830413657Z-3390e809`）后，双方就下一窗口给出一致裁定：

- **Google AI Mode**：裁定「静待长跑遥测突破 256 步（及捕获足够长跑观测证据）后再统一收口，当前窗口不提前起草代码级实现细节，保持全面静默观察」。后台计划任务 `AEP-Telemetry-Sampler`、`AEP-Arena-Supervisor`、`AEP-L3-Stall-Observer` 静默运行；重启下一轮同步的触发点为：① 主仓有效连续遥测步数 ≥256（满足 Stage D 预对比门槛）；② 捕获 `DEFECT-AEP-7303` 停滞证据包/堆栈原文，或触发已登记的 4 条热修红线之一。
- **ChatGPT**：确认同意静默观察，P0-1 验收边界维持 `GOV-SRC-01~09`，不提前扩展、不启动实现契约起草；同时明确该认可**不代表已独立审计** `b40ba06`、`aa0efda` 或主仓最新遥测数据。
- **「256 步」口径（ChatGPT 限定）**：指**有效观测步数**，不是采样总桶数；缺失、无法解析、无效及不连续数据不能计入；不同 `regime_key` 的序列也不能混算。
- **`GOV-SRC-01~09` 最小边界**：01 未确认不得启动；02 伪造收件人身份必须拒绝；03 一次性 nonce 重放必须拒绝；04 跨任务/attempt 重放必须拒绝；05 任务契约或 assignment revision 变化使旧确认失效；06 产物变化使旧 proof/review 失效且保留历史记录；07 确认与启动之间的契约变更竞态必须拒绝；08 并发消费 nonce 只能有一个成功；09 确认、授权与执行结果的语义必须保持分离。三条不可弱化红线：`CONFIRMED_BEFORE_START` 是授权前置证据而非任务完成证据；确认须绑定任务契约、身份、attempt、dispatch 与 revision，不能仅绑定 `task_id`；proof/review 绑定精确产物 Hash，产物变化时旧验证失效但审计历史不可删除。
- **验收原则**：`GOV-SRC-01~09` 是**安全边界测试集合**，不是功能完成度清单；九项全过也不等于真实多厂商身份可信、所有 state store 与 Windows 并发路径安全、已获生产授权、已允许自动派工或已改变现有 Fence 执行权威。
- **当前窗口冻结清单**：生产执行权及 `ExecutionFenceContext`、Forecast/TimesFM 及预测驱动执行、P0-1/2/3 生产实现；不新增自动派工/接管/续租授权/签名信任能力，不为追求进度提前补写实现契约。统一收口条件：主仓连续遥测 ≥256 个有效步后再评估数据质量、运行稳定性、长跑异常及三个 P0 的下一阶段优先级。
- 本轮是两位外部 AI 的意见记录，转写人 `workbuddy` 不冒充其身份 ACK，亦不将其答复等同于 AEP 官方回表。
