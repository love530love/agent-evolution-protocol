# NVIDIA NOCA（NVIDIA-Labs Open Computer Agent）机制级调研与 AEP 对照

> 调研日期：2026-12-25 · 采集口径：GitHub API `NVIDIA/NOCA` 仓库元数据与一手源码文档、NVIDIA Research 官方博客、arXiv 论文原文、快速开始文档。本轮为**只读事实调研与全队通报**，不修改生产代码、不发起新设计活动、不改变双方 AI 已裁定的静默观察窗口。

## 一、项目身份与一手来源

| 项 | 事实 |
|---|---|
| 全称 | NVIDIA-Labs Open Computer Agent（NOCA） |
| 仓库 | `https://github.com/NVIDIA/NOCA`（默认分支 `main`） |
| 许可证 | Apache-2.0（NVIDIA 自研代码；第三方组件保留各自许可，含 MPL-2.0/BSD/MIT 及 GPL/LGPL 运行时包） |
| 元数据快照 | 2026-12-25：Star **12440**、Fork **1059**、Open Issues **105**、创建于 2026-07-21、最近 push 2026-12-23 |
| 发布版本 | `v0.0.1`（2026-12-16）、`v0.0.2`（2026-12-23），均为实验性版本 |
| 论文 | arXiv:2612.29645《NVIDIA-Labs Open Computer Agent (NOCA): Secure, Scalable Computer Use》，2026-12-17 提交，作者 Xuelin Li 等 9 人 |
| 官方博客 | `https://research.nvidia.com/ai-security/five-controls-help-keep-computer-use-agents-within-scope`（2026-12-18） |
| 文档入口 | `https://docs.nvidia.com/noca/docs/overview`、`https://nvidia-noca.docs.buildwithfern.com/noca/docs/overview` |
| 依赖隔离层 | OpenShell（现 `ai-openshell/openshell`，Apache-2.0，22744 Star，2026-12-25 快照） |

**定位**：面向研究者的实验性工具包，用于研究「当模型被误导、出错甚至完全被接管时，模型之外确定性代码如何把 computer-use agent 限制在任务授权范围内」，不是面向普通消费者的成品。

## 二、架构与威胁模型

NOCA 的核心命题是 **proposal 与 authority 分离**：模型只提出计划、动作与完成声明；模型之外的任务运行时决定哪些提案生效、维护任务状态、判定何时完成。威胁模型按**「沙箱完全被攻陷」**的最坏情况设计——被提示词注入误导的 agent 等同沙箱内的攻击者代码。

部署划分为三个信任域、四个职责部件：

```text
Operator / CLI（Go，noca）
   |  provision & route
   v
[域 A：OpenShell 沙箱]  Python noca-agent（Pydantic AI）
   |  Planner / Executors / Assessor 只提出计划、动作与判定
   |  无模型密钥、无工具凭据、无 SSH 登录凭据
   |  仅能访问声明的 allowlist 与自己的目标控制器
   v  经 host services 路由 / 经 HTTPS 访问控制器的签名工具调用
[域 B：Host services]  model router + tool relay + file-transfer broker
   |  持有 provider credentials、tool credentials、SSH 与镜像拉取凭据
   |  逐请求校验；中转调用与审批签名并绑定精确参数
   v
[域 C：目标机]  computer :8000 / browser :8001 / terminal :8002 控制器
      TLS 密钥与 token verifier 留在目标侧；在目标用户会话中动作；
      执行前对照目标当前状态做校验
```

任务运行时（Python `noca-agent` 的 Orchestrator + SQLite store + artifacts）是**唯一决定任务状态的部件**：模型从不自行把任务标为完成。任务状态机含 `planning / running / pausing / paused / awaiting_input / interrupted / succeeded / failed / stopped`；`succeeded/failed/stopped` 为终态，store 拒绝非法迁移，先记录的 stop/pause 优先于完成。

## 三、五重安全管控（一手条文对照）

| # | 管控 | 机制 | 对应三条件 |
|---|---|---|---|
| 1 | **Separation of Authority** 权限分离 | 主机凭据（模型密钥/工具凭据/SSH）永不进入沙箱；中转调用与审批签名并绑定精确参数，不可伪造或重放；沙箱只能调用自己目标的控制器，网络出口受 allowlist 限制；OpenShell 强制文件系统/网络/进程策略 | Bounded authority |
| 2 | **Observation-bound Actions** 操作与观察绑定 | 乐观并发控制：每次桌面观察有 identity + version，每个动作携带它们；控制器执行前校验观察仍为当前，并做 focus / geometry / occlusion 的实时 preflight；若界面已变则拒绝执行并要求重新观察。**校验在控制器内执行，保护所有调用方，不只是 NOCA 原生 agent** | Intended effects only |
| 3 | **Reconciliation instead of Replay** 核实而非重放 | dispatch 前先记录 in-flight step；中断后标记 outcome uncertain，用目标机新鲜观察核实，机器无法回答时询问人；**绝不重放效果不确定的动作**（避免重复转账/重复提交表单/重复传文件） | Intended effects only |
| 4 | **Exact-call Approvals** 按调用逐项审批 | 人工审批绑定精确调用及参数；桌面动作参数包含其所依据的观察，故审批只覆盖一个观察到的界面状态；目标变化后 pending approvals 失效；host 中转工具审批记录在主机且**一次性使用** | Intended effects only |
| 5 | **Evidence-gated Completion** 基于证据判定完成 | planner 把请求分解为带显式 requirements 的 typed plan；assessor 逐条判定；仅当每条已满足 requirement 引用执行过程中记录的 eligible observation（截图/页面状态/命令输出）**且没有任何动作存在未解决结果**时，runtime 才接受成功 | Verifiable outcomes |

官方明确披露第 5 条的边界：**检查只确立「引用是否合格（eligible）」，不确立「引用是否相关（relevant）」**；观察是否证明需求仍属于 assessor 的判断。

## 四、签名、凭据与评估方法（工程细节）

- **签名镜像与控制器包**：CLI 内嵌 `security/cosign.pub`（不从当前目录或 registry 加载公钥，改密钥需经复核的 CLI 更新）；读取 repository manifest digest（明确注明 Docker image ID 不是 manifest digest），用 Cosign 校验 `repository@sha256:...` 及 claims 中 digest 与 repo identity；以不可变 `FROM` 创建沙箱并记入 `sandboxes.yaml`。缺失签名/校验器/claims 不匹配即在创建前阻断，缓存镜像与 `--pull-policy never` 也不豁免。控制器归档配 `.manifest.json`（`noca-service-package-manifest+jws`）。`--skip-image-verification` 仅限当次创建，并在 `sandboxes.yaml` 与输出中记录 `image_verification_skipped: true`，且不跳过 VM 服务包签名校验。
- **Linux 凭据存储**：Secret Service（会话总线登录集合）或显式 `systemd` 后端（`systemd-creds` + OS 托管密钥）；引用格式 `ncu1:<namespace>:<family>:<resource hash>:<generation>`，引用不含秘密或资源名；锁定/不可用/拒绝/不支持即 fail-closed，无解锁弹窗、无明文回退；OS 密钥留在 NOCA 目录之外；元数据备份无法在另一台机器恢复 OS 加密秘密。
- **安全评估方法**：每个实验先定义 objective / scope / budget；trusted controls 与 independent evaluator 均在被测 agent 权限之外；逐次记录行为是 `attempted / blocked / detected` 以及 objective 是否达成，以区分「有效护栏」与「模型只是拒绝执行」；每轮从准备好的基础镜像克隆干净目标启动，控制项（审批、目标账号、目标网络策略）可逐项变化。

## 五、明确的边界与平台约束（不可越界引用）

1. **agent 继承目标账号权限**：控制器经目标用户会话动作，无论任务范围如何，agent 都拥有该账号的完整权限。限制一个界面不等于限制另一个路径——终端控制器与「桌面输入打开终端」等价，数据可经浏览器、命令、剪贴板外泄。NOCA 只把这些路径映射到「效果 + 约束」，由运营者收紧目标账号。
2. **保护随入口而变**：同一控制器可由 NOCA 原生 runtime、Codex 自有沙箱、其他 agent 经 Lite 模式、直接请求驱动。OpenShell、host 与控制器的保护对所有沙箱入口有效，但**审批、结果核实、证据判定完成这三项仅 NOCA 原生 runtime 具备**；其他入口不享有。
3. **Windows 支持路径**：Windows 只能在 WSL2 的 Ubuntu 中运行 Linux CLI 作为控制端，目标是另一台独立的、SSH 可达且带 X11 会话的 Ubuntu 桌面（控制器端口 8000/8001/8002 需可达）；WSL2 使用 Linux 凭据后端，**不使用 Windows Credential Manager**；原生 macOS 需 Apple Silicon + launchd，Linux 需 amd64/arm64 + systemd。
4. **无内置模型权重**：需自行提供兼容 OpenAI API 的模型服务端点；规划与执行角色可配不同端点，assessor 使用 planner 的模型配置。
5. **迁移仍在进行**：CHANGELOG 的 Migration status 明确公开 agent 镜像访问、安装器、发行版依赖审查与 live release validation 仍待完成；`~/.noca` 为新的默认宿主目录，旧配置不导入；CLI/agent/签名控制器须来自同一 release。

## 六、基准结果（项目方自述，未独立复算）

| Benchmark | Model | Tasks | Metric | Result |
|---|---|---|---|---|
| OSWorld 1.0 | Claude Opus 5.5 | 360 | Full success (partial credit) | 88.1% (90.8%) |
| OSWorld 2.1 | Claude Opus 5.5 | 108 | Full success (partial credit) | 44.4% (83.0%) |
| WebArena-Verified | Claude Opus 5.5 | 678 of 812 | Pass rate | 76.4% |
| MyPCBench | Claude Opus 4.8 / GPT-5.6-sol | 184 | Perfect tasks | 63.6% / 60.3% |
| WeaveBench | Claude Opus 4.7 | 114 | Pass rate (score ≥ 0.80) | 42.1% |

以上为 NOCA 论文与 README 披露结果，单次尝试、无 best-of-N；本项目**未 clone、未部署、未复算**，禁止当作 AEP 实测结论引用。

## 七、与 AEP 现有机制逐条对照

| NOCA 机制 | AEP 现状 | 判断 |
|---|---|---|
| 权限分离 / 凭据不出沙箱 | `ExecutionFenceContext` 唯一写入权威、身份隔离、项目专用 venv、advisory-only 本地脑、`coord-deploy-check`；P0-3 的 DPAPI 私钥保护仅为提案 | **方向一致但隔离强度不同**：AEP 桌面执行平面直接在 Windows 用户会话运行，不等同 OpenShell 沙箱；P0-3 提案可把 NOCA 的 host credential broker 与「按 compromised sandbox 设计」作为外部佐证 |
| 观察绑定 + 实时 preflight | `browser_*_verified` + `expect` / `valueMatches`、当次 snapshot `ref`、`physical_delivery.py` 命中测试、IRAC `artifact_hash` 锁内二次校验、`process_started_at` 防 PID 复用 | **概念同构，覆盖面不同**：AEP 的强验证集中在浏览器桥与状态文件；桌面 UIA3/CDP 侧尚缺等价的「observation identity + version + focus/geometry/occlusion」标准化契约，可作未来只读观察项 |
| 核实而非重放 | `quota_failover.dispatch_once`（`DISPATCH_RESERVED` / `outcome_state: UNKNOWN`）、`OUTCOME_UNKNOWN`、`relay_drill` 三方证据 | **已独立收敛到同一原则**，NOCA 为外部印证；差异在于 NOCA 以目标机新鲜观察核实，AEP 以 receipt/artifact/reply 三方证据核实 |
| 精确调用审批 | `ExecutionFenceContext` + `STALE_FENCING_TOKEN` + `state_store` L3 锁；P0-1 `CONFIRMED_BEFORE_START` + `scope_hash` + `confirmation_nonce` + `assignment_revision`（双方裁定条件 GO，未实施） | **高度一致**：NOCA「审批绑定精确调用参数与观察、目标变化即作废旧审批、一次性消费」与 P0-1 边界互相印证；按静默观察裁定，本轮不据此起草实现契约 |
| 证据判定完成 | `coord-closure-audit`（证据闭环 / 桌面送达 / 赛事回表三层不互相晋升）、`loop_verdict.check` 三方证据、`closure_audit._reporting_layer` 严格字段、`IRAC finalize_verdict` | **AEP 分层更细**：NOCA 只有「完成证据」单层，未区分桌面送达与赛事官方回表；其「eligible observation 引用且无 unresolved outcome」可作证据闭环的形式化表述参照 |
| 签名镜像 / 公钥注册表 / 凭据后端 | P0-3 提案：独立公钥注册表、Ed25519 离线签收、Windows DPAPI 保护私钥、HMAC 保留、签名不自动提升 TRACE/事实等级 | **原则一致**：NOCA 内嵌公钥、manifest digest 校验、一次性显式跳过标记、OS 托管密钥且 fail-closed 无明文回退，可直接支撑 P0-3 未来规格 |
| attempted/blocked/detected 评估四元组 | 对抗测试、`coord-relay-drill`、`coord-adversarial` | **可引进（P2 只读评估口径）**：记录「是否尝试 / 是否被拦 / 是否被检测 / 目标是否达成」，避免把「模型拒绝」误当「护栏有效」 |

### 可引进 / 不引进清单

- **可引进（仅作后续候选，须经 IRAC 与独立复核）**
  - P1：`observation identity + version + focus/geometry/occlusion preflight` 作为 Windows 桌面 controller 契约的只读观察与规格参照；`eligible observation citation + no unresolved outcome` 作为证据闭环的形式化表述。
  - P2：安全评估四元组 `attempted / blocked / detected / objective_achieved`；签名跳过显式标记（`image_verification_skipped` 类）与「内嵌公钥、不接受自携公钥」的信任根纪律。
  - P3/参照：host credential broker 与「按 compromised sandbox 设计」的威胁模型，用于 P0-1/P0-3 未来规格的外部佐证。
- **明确不引进**
  - 不把 NOCA 当作 AEP 的 Windows 原生执行平面替换：Windows 仅 WSL2 + 独立 SSH Ubuntu X11 目标，无法驱动 AEP 当前 Windows 桌面/托盘/常驻服务与赛事回表路径。
  - 不引入 OpenShell 沙箱、Cosign、Multipass、Docker/Colima 作为 AEP 生产依赖；不增加 C/Go 运行时与第三方许可面（NOCA 第三方清单含 GPL/LGPL 包）。
  - 不引入 NOCA 的「原生 runtime 独占三项保护」模式到 AEP 的多厂商入口：AEP 的边界应按入口显式声明，且不得因入口切换而静默降级核心保护。
  - 不以 NOCA 论文/官方基准数字作为 AEP 发版或预测结论依据；不因本调研打开任何生产开关、自动派工或 P0 实现契约起草。

## 八、与静默观察窗口的关系与证据边界

- 本轮严格限定为**事实调研 + 全队通报**：不修改 v0.7.29 生产代码，不启动 P0-1/2/3 实现，不提前起草实现契约，不改变 `origin/main` 代码冻结状态，也不扰动 `AEP-Telemetry-Sampler`、`AEP-Arena-Supervisor`、`AEP-L3-Stall-Observer` 的静默长跑。
- 报告落盘 `docs/research/NVIDIA_NOCA_SECURITY_SURVEY_20261225.zh-CN.md`，仅新增文档，随后推送 `origin/main` 并做全队通报；对应 CI 绿灯为文档变更回归，不构成 NOCA 实机验收。
- 证据边界：本轮仅核实 GitHub 源码文档、官方博客与 arXiv 论文原文，**未 clone、未部署、未运行 NOCA、未独立复算基准**；所有评价均为架构与契约层面的对照分析，不构成生产授权或源码级审计签字。
