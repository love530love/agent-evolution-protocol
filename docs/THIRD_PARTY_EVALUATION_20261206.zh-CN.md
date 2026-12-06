# 第三方设施评估：llm.asm / modern-web-guidance / agentmesh

- 评估日期：2026-12-06
- 评估人：`workbuddyai`
- 评估原则：项目既有约定「开源只引协议，不引运行时」；未 clone、未安装、未执行任何仓库代码，结论仅基于仓库公开信息与 AEP 现状对照
- 事实来源：GitHub 仓库页、README、`gh api repos/*` 元数据

## 0. 结论摘要

| 仓库 | 类型 | 与 AEP 相关性 | 建议 |
|---|---|---|---|
| `alesha-pro/llm.asm` | 裸机推理运行时 | 低 | **不引入**；仅作本地推理硬件路线参考 |
| `GoogleChrome/modern-web-guidance` | Skill + CLI（Node 22） | 低-中 | **可选、开发期使用**；不进 AEP 运行时依赖 |
| `google/agentmesh` | 运行时 + 协议 | **高** | **只引协议设计，不引 Go 运行时**；建议做一次概念映射 |

一句话：三个里只有 `agentmesh` 值得动，而且值得动的是它的**授权与身份模型**，不是它的节点程序。

## 1. `alesha-pro/llm.asm`

### 事实

- 定位：UEFI 直接启动到 Ring-0 的裸机 AI OS，纯 x86-64 NASM + 手写 Ampere SM86 SASS，在单张 RTX 3090 上跑 Qwen4-35B-A3B（UD-IQ4_XS，64K 上下文，约 150 tok/s）。
- 附带：Tiny C 编译器 + RAM-FS 热加载、framebuffer 分屏 UI、纯汇编 e1000 TCP/IPv4、OpenAI 兼容 `:8080`。
- 元数据：6,188 stars、914 forks、MIT、主语言 Assembly、2026-11-25 创建、2026-12-05 最后推送。
- 明确限制：绑定 Ampere/SM86（RTX 5090 需单独 SM120 构建，多个二进制未移植）；需要 UEFI/OVMF/GPU passthrough；Tiny C 是子集；实验性极强。

### 与 AEP 的关系

AEP 是协调协议与工具链，不做推理引擎。AEP 的本地模型是 `.models/Qwen3-0.6B`，只做 advisory/propose，不参与判断、心跳或关单。llm.asm 解决的是“如何在没有 Linux/CUDA 的情况下跑 35B MoE”，与 AEP 的“如何让多个 agent 可靠地派工与验收”不在同一层。

### 建议

**不引入运行时。** 理由：

1. 硬件特定（RTX 3090 / SM86），换卡即不可用；
2. 裸机 UEFI 部署与 AEP 的 Windows 常驻进程模型冲突；
3. 它没有可抽取的协调协议——它是实现，不是协议；
4. 引入它不会让任何一条 AEP 派工路径更可靠。

保留价值：如果未来要做“脱离宿主 LLM 的本地推理节点”，它的 SASS/GSP-RM 路径和 benchmark 方法可作为硬件选型参考。仅记录，不落地。

## 2. `GoogleChrome/modern-web-guidance`

### 事实

- 定位：给 coding agent 注入现代 Web 平台最佳实践的 **skills**，覆盖 277 个现代 Web 特性（CSS/布局、性能、表单、可访问性、内置 AI）。
- 使用方式：`npx modern-web-guidance@latest install|search|retrieve|legacy-scan`，需要 Node.js 22+。
- 元数据：29,272 stars、1,288 forks、Apache-2.0、2026-03-23 创建、2026-12-02 最后推送；由 Chrome/Edge/Firefox/MDN 团队共同维护。

### 与 AEP 的关系

AEP 有 Web 面（托盘看板、workspace index、HTML 预览），但核心不是 Web 开发。这个 skill 的真实价值在于：当 AEP 需要 agent 生成或改造 Web 控制台时，能避免 agent 退化成“大量 legacy JS + 重 polyfill”。

它与 AEP 的 `skill-manifest` 体系不冲突，但会引入 Node 22 工具链和 277 份指南的体积。

### 建议

**可选，开发期使用，不进 AEP 运行时依赖。** 具体：

- 如果近期要重做 Web 控制台/看板：在开发会话里临时 `npx ... search/retrieve`，把相关指南喂给 agent，用完即弃；
- 不把它写进 `pyproject.toml`、不写进常驻进程、不写进 skill-manifest 的必需项；
- 不建议 `legacy-scan` 直接扫 AEP 仓库——AEP 的 HTML 主要是报告与预览，不是产品前端，收益低。

## 3. `google/agentmesh`

### 事实

- 定位：AI agent 的私有网络。`control-plane` 验证加入者并签发短期、可离线验证的 credential；`router` 做 well-known peer、relay 与 discovery；`node` 发布工具/模型/服务，支持 MCP、A2A、ACP、OpenAI 兼容端点。
- 关键设计：
  - **默认不可达**（“Nothing is reachable by default”）；
  - 授权基于 **service name**，不是地址/端口；
  - 身份来自 identity provider（OIDC / bootstrap token），credential 绑定节点密钥；
  - 能直连则直连，不能则 relay；
  - 零信任细节：Biscuit 过期/吊销、RFC 9421/9530 签名、防重放、`SO_PEERCRED` 守护。
- 元数据：1,888 stars、258 forks、Apache-2.0、Go、2026-04-21 创建、2026-12-05 最后推送；pre-1.0，明确“非 Google 官方支持产品”。

### 与 AEP 的关系（高）

AEP 已经有一套身份与传输：`agent_identity`（精确名字）、`presence`（TTL）、`session_lease`（写域租约）、`claim`（认领）、文件信箱 + UIA/CDP。agentmesh 与 AEP 在**问题域上重叠**：都关心“谁可以调用谁、凭什么、失败了怎么办”。

差异：

| 维度 | AEP 现状 | agentmesh |
|---|---|---|
| 身份 | 协作区登记名 + presence 自报 | OIDC/bootstrap → 短期可离线验证 credential |
| 授权 | 按 agent/task/路径 claim + lease | 按 service name，默认不可达 |
| 传输 | 文件信箱、UIA、CDP、CLI-native | 直连 + relay，MCP/A2A/ACP |
| 失败语义 | fail-closed、VERIFIED 才关单 | 策略拒绝、credential 过期 |
| 成熟度 | 生产自用、有 2,300+ 测试 | pre-1.0，两个 public testnet |

### 建议

**只引协议设计，不引 Go 运行时。** 直接引入 `agentmesh-node` 会造成两套身份、两套传输、两套授权并存，违反“一个写者、一个真相源”的既有纪律。

值得借鉴并做映射的三点：

1. **service-name 授权**：AEP 现在按 agent 名派工；agentmesh 按“服务名”授权。可评估在 `dispatch-envelope-v1` 里增加 `service` 字段，把“谁能调用哪个能力”从 agent 名解耦。
2. **默认不可达**：AEP 的 fail-closed 已接近，但缺一条显式规则——“未声明的 capability 一律不可调用”。可写进 `agent-capability-bundle-v1` 的校验。
3. **短期可离线验证 credential**：AEP 的 presence TTL 是自报，agentmesh 是签发+可离线验证。可评估给 `session_lease` 增加一个由协调者签发、带过期与签名的短票据，替代部分自报信任。

不建议引入：`agentmesh-control-plane`/`router`/`node` 运行时、Go 依赖、OIDC 基础设施。AEP 的部署面是单机 Windows，没有多节点 mesh 的需求。

## 4. 引入矩阵

| 能力 | 引入形态 | 是否现在做 |
|---|---|---|
| 裸机 35B 推理 | 运行时 | 否 |
| 现代 Web 指南 | 开发期 skill（npx） | 可选，按 Web 控制台需求 |
| service-name 授权 | 协议字段 + 校验 | 建议评估 |
| 默认不可达 | 文档规则 + capability 校验 | 建议评估 |
| 短票据 credential | lease 扩展 | 建议评估，风险较高 |
| agentmesh 节点/router | 运行时 | 否 |

## 5. 建议的下一步

1. **agentmesh 概念映射**（优先）：产出一张 `AEP 字段 ↔ agentmesh 概念` 对照表，只读、不改运行时，判断 `service` 字段是否值得进 `dispatch-envelope-v1`。
2. **modern-web-guidance**：等 AEP 真要重做 Web 控制台时再临时接入，不预装。
3. **llm.asm**：记录为“不引入”，仅在硬件路线讨论中引用其 benchmark 方法。

## 6. 边界声明

- 本文没有 clone、安装或执行三个仓库的任何代码；所有结论来自公开 README/元数据与 AEP 源码对照。
- 未对 `agentmesh` 做安全审计；pre-1.0 项目的 API 与协议仍可能变化。
- “建议评估”不等于“已采纳”，任何协议字段变更仍需走 `coord-improvement propose|advance` 与独立复核。
