# v0.8.3 需求盘点草案（2027-01-02，冻结前讨论稿）

> 依据：R31/R32 四位独立评审（ChatGPT、AI Mode 网页全包、gemini-3.8-flash、gemini-2.5-flash）一致裁决 APPROVE 0/0/0，并给出统一的后续边界：**v0.8.2 冻结，v0.8.3 仅在出现独立、明确的业务需求时启动；不为关闭已关闭问题堆叠改动；不为文档措辞绝对化引入额外机制。** 本草案只做需求盘点与边界确认，不写代码。

## 已冻结约束（不可协商，来自 VETO_ITEMS 汇总）

1. 不宣称 Windows 与 POSIX 具有相同连续句柄级身份绑定；不宣称 A→B→A 消除。
2. 不弱化现有 fail-closed 身份校验；不放宽红线文件（safety_gate.py / ledger.py / test_coord_live.py）。
3. 不在纯状态机迁移中读系统时钟或把模型自然语言当健康/配额/ACK 依据。
4. git subprocess 前后检查不得被描述成执行期连续绑定。
5. 纯 stdlib 基线不破坏（外部能力走 sidecar/独立版本，schema 冻结边界适配）。

## 候选需求池（按证据强度排序）

### C1 持锁测试第二 release 屏障（非阻断遗留，多轮评审提及）
现状：锁类测试依赖既有时序；评审建议由主进程控制第二个屏障释放，消除宿主负载型 flake 的最后一类来源。
- 范围：仅测试基建，零生产代码改动。
- 验收：全量 pytest 在高负载宿主连续 3 轮零 flake。

### C2 桌面视觉执行通道（SkyCUA 候选，见 SKYCUA_DESKTOP_PROVIDER_EVALUATION_20270102.md）
缺口：WorkBuddy/WorkBuddy AI 无 UIA 树只能 OCR；SkyCUA-9B（Apache-2.0）截图→动作接口与 AEP capture+osinput 积木即插即用。
- 范围：**协调工具层，不进 AEP stdlib 核心**；WSL2 vLLM sidecar + provider 注册。
- 决策点：用户确认后才下载权重（~18GB）；Stage 1 grounding 实测通过才进 Stage 2。
- 风险：Linux-only 引擎走 WSL2 直通未验证；坐标映射是主要适配工作量。

### C3 Windows 残余窗口的可选原生句柄评估（评审建议，需求未出现）
AI Mode 评审原话：如需进一步收窄 A→B→A 残余窗，可探索显式可选的 Win32 原生句柄扩展，但**标准库下当前分级声明是最优且唯一诚实的解法**。
- 触发条件：只有出现"业务真的需要 Windows 读取期连续绑定"的独立需求才启动；当前无此需求 → **挂起**。

### C4 上层工作流集成（评审建议，方向未定）
把 H1/H2/H3 的已验收原语接入更高层工作流（如 handoff_cli / local_takeover_brain 等他人 WIP 的正式化）。
- 触发条件：等对应 WIP 的所有者提交或明确移交；**不代提交他人 WIP**（身份边界硬规则）。

### C5 兜底梯子工具化（本轮产出，协调层）
浏览器/AI Web 投递兜底梯子（osinput.py 七层梯子）已实战验证；可整理为独立 skill/脚本包供所有轮次复用。
- 范围：纯脚本整理 + 文档，零核心改动；与 C2 共享 osinput 执行器。

## 明确不做（本轮否决池）

- 不改 H1/H3 状态机与 Schema；不做自动调度/自动重试/后台守护进程。
- 不为降 flake 增加重试次数或放宽超时；不引用论文数字当本机能力。
- 不在无独立需求时启动 Windows 原生句柄实现（C3 只做评估不落码）。

## 下一步

1. 用户对候选池排序/砍单（尤其 C2 的下载授权）。
2. 定稿后：版本三处 bump → CHANGELOG → 按既有发版约定走 R 轮评审 → tag/Release。
