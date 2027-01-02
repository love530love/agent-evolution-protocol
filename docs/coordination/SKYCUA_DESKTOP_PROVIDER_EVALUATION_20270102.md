# SkyCUA 桌面执行器候选评估（2027-01-02）

> 状态：**候选评估，未安装、未运行、未注册 provider**。所有数字均来自官方仓库/论文，本机可行性为纸面推算，不做任何"已实测"表述（REA 纪律）。

## 1. 已核实事实（2027-01-02 只读核查）

- 官方仓库：https://github.com/Accio-org/SkyCUA（阿里 Accio 团队，Apache-2.0，代码+权重+训练数据）
- 论文：arXiv:2612.48821《SkyCUA: Towards Real-Time Computer-Use Agents》（2026-12-30）
- 权重：HF collection `Accio-Lab/skycua`；SkyCUA-27B（底座 Qwen3.8-27B，约 57GB）与 SkyCUA-9B（底座 UI-Venus-2-9B）；数据集 `Accio-Lab/SkyCUA-Data`
- 机制：**快慢双通道共享一个常驻 vLLM 主干**——快路径单次前向直接出动作（零思考 token）；遇犹豫/原地打转切慢路径显式推理，产出**简短计划回传快路径**继续执行；跨轮复用视觉特征
- 接口：`skycua-serve` HTTP 服务（默认 127.0.0.1:8000，`/readyz` 就绪探针）；客户端 = **截图 + 任务文本 → 结构化动作**，由接入应用执行后回传下一帧截图（`examples/predict.py` 多轮客户端）
- 官方数字（作者自测）：27B 在 OSWorld-50 `57.62%→65.62%`、WebArena-282 `54.26%→62.77%`、ScaleWoB-162 `77.78%→84.57%`、WebGames-22 `63.64%→54.55%`（唯一回退项）；模型单步耗时约 4× 提速。9B 版 OSWorld-50 `53.62%`，但点击速率 558 CPM（3.65× 于基线），反射类任务延迟 208ms
- 部署：vLLM 统一引擎需 **Linux x86-64 + CUDA 工具链**（uv + python 3.12，`requirements-vllm.txt`）；另有 Transformers 后端（轻量，Windows 兼容性未验证）；支持 `--fast 0 --slow 1` 分离 fast/slow worker

## 2. 与 AEP 的契合点（为什么值得评估）

### 2.1 精确填补能力缺口
现有桌面通道 5 个 provider（sbroenne/shuyu/mcpcontrol/mario/cursortouch）**全部是 UIA 控件级**。已知硬缺口：WorkBuddy / WorkBuddy AI 无 UIA 树，只能 OCR 猜坐标。SkyCUA 是**纯视觉定位**（截图→动作坐标），正好补这个缺口，且定位精度远高于 OCR 坐标猜测。

### 2.2 与既有积木即插即用
SkyCUA 的闭环 = 「截图 → 动作 → 执行 → 下一帧截图」，其中**执行器外置**。AEP 已有三块积木：
- 截图：`capture` 的 `PrintWindow(hwnd, hdc, 2)` 后台捕获（不抬窗口，`BACKGROUND_CAPTURE_UNVERIFIED` 语义已有）
- 执行：`osinput.py`（2027-01-01 建成的 ctypes SendInput 真人级输入层，即浏览器投递兜底那套）
- 治理：全局输入租约（影响前台/键鼠的操作必须串行持锁）、事件 ID、REA 证据分级

### 2.3 快慢双通道与 AEP 设计原则同构
| SkyCUA | AEP 对应 |
| --- | --- |
| 快路径（一次前向出动作） | 确定性执行通道（UIA 命中时的直接派发） |
| 慢路径（犹豫才深想，产简短计划） | 证据优先复核（"只认证据不认自报"）、complex 任务才进 coord-reasoning |
| 计划回传快路径 | handoff pack 交接简报（digest-first） |
| 视觉特征跨轮复用 | 会话内上下文复用，减少重复快照开销 |
| 动作结构化输出 | `agent_result`/结构化回执，不收自然语言当状态依据 |

WebGames 的回退（-9pp）本身就是诚实信号：快通道有代价，深度任务仍需慢路径——与 AEP「不确定状态显式入账」一致。

## 3. 本机可行性推算（RTX 3090 24GB，纸面）

| 模型 | FP16 显存 | 本机结论 |
| --- | --- | --- |
| SkyCUA-9B | ~18-20GB | 24GB 卡上**可行**（KV cache 紧张；FP8/INT8 宽裕）；延迟/点击率卖点保留 |
| SkyCUA-27B | ~54GB | **本地不可行**；4bit 量化 ~15GB 理论可跑但精度无官方数字，不作为评估基线 |
| vLLM 引擎 | Linux only | 走 **WSL2 GPU 直通**（本机已有 WSL Ubuntu；CUDA on WSL2 需重装驱动侧 cuda toolkit，未验证） |
| Transformers 后端 | 平台未声明 | Windows 原生可行性未知，评估时以 WSL2 vLLM 为主路径 |

## 4. 风险与边界（先写下来，不踩时再说）

1. **平台**：vLLM 引擎官方只给 Linux 路径；Windows 原生 serving 未验证。
2. **坐标映射**：模型输出坐标的空间定义（归一化 vs 像素、DPI 缩放、多显示器）需在接入层做映射与验证——这是执行器适配的主要工作量。
3. **Win32 深水区**：原生菜单/托盘/UAC 弹窗的视觉覆盖未验证；UIA 通道命中时仍应优先 UIA（provider 调度默认控件级优先）。
4. **安全边界不变**：全局输入租约串行、不破后台捕获约束、UIPI（执行方 IL ≥ 目标）、UAC 不绕过、fail-closed。
5. **REA 纪律**：数字全部来自作者自测；接入 AEP 前必须做本机 grounding 实测（screenspot 类）+ 一次最小闭环验收，不得引用论文数字当作本机能力。

## 5. 分阶段接入提案（决策点显式标注）

- **Stage 0（本轮已完成）**：本评估文档落盘，登记为候选。未安装任何东西。
- **Stage 1（需用户点头）**：clone 仓库（只读代码研读，不执行）+ 下载 SkyCUA-9B 权重（~18GB，磁盘/带宽成本）→ WSL2 vLLM 起服 → 用本机真实截图跑 grounding 小样本（`tools/evaluate.py` 的 screenspot 类 split）。
- **Stage 2**：最小闭环验收——单任务：PrintWindow 截图 → predict → osinput 执行 → 截图 diff 验证；全程持全局输入租约、带事件 ID，回执按 REA 分级。验收判据仿照桌面 MCP：`启动成功 → 工具发现等价（/readyz）→ 控件可用等价（grounding 命中）→ 原会话投递 → ACK`。
- **Stage 3**：作为**视觉类 provider** 注册进 `coord-desktop`（新增 provider 类型或以 profile 形式接入），与 5 个 UIA provider 同一张调度表竞争，默认仍控件级优先。
- **不做的事**：不自动安装、不下载 57GB 的 27B、不在 v0.8.2 已冻结主干上塞任何代码（属 v0.8.3+ 范围）、不在无租约时动键鼠。

## 6. 结论

SkyCUA 是 AEP「无 UIA 缺口」的第一个高潜力补位候选：接口天然匹配（执行器外置 + 截图进出），9B 版本本机硬件可行，快慢双通道与 AEP 治理原则同构。建议按 Stage 1 推进，**等用户确认后再动手下载**。
