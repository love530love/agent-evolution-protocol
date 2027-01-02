# SkyCUA 源码模式研读（2027-01-02，克隆研读 F:\PythonProjects1\SkyCUA，浅克隆 163MB）

> 目的：只提炼**算法与方案**整合进 AEP，不在本机跑权重（用户指示：保持多 agent 协作 + ComfyUI 等场景下整机流畅）。所有引用均给出文件/行为出处；Apache-2.0 允许借鉴实现思想（保留出处注明）。

## P1 快路径的本质：因式分解动作头，不是"更快的 LLM"

`src/skycua/unified_agent.py`：快路径**不生成文本**——`op_head`（离散操作分类）+ 参数头字典（key/combo/direction/amount/grounded/flags 各自独立分类）+ `point_scores` 注意力指针（`attn_fused_v2`，`subpatch_local` 偏移解码）。
**一次前向 = 操作 + 参数 + 落点**，这就是 4× 提速的来源。

→ **AEP 借鉴**：快通道执行决策可以由小模型/规则头承担（用户指示项目可自带小模型——正解是让小模型跑**因式分解头**这类轻决策，而不是让它写长文本）；当值指挥 agent（大模型）只在慢路径出现。

## P2 think-gate：8/11/14 维运行时遥测骨架（无神经网络可算）

`src/skycua/routing_features.py`——切换快慢通道的门控特征，**全部是运行时可观测量的归一化标量**：

| 代 | 特征 | AEP 对应物（已有或易建） |
| --- | --- | --- |
| v1(8) | `op_prob` / `op_entropy` | 动作置信度（模型输出或规则得分） |
| v1(8) | `patch_prob` / `patch_entropy` | 落点分布熵（视觉定位确定性） |
| v1(8) | `is_loop` / `loop_count_norm` | `canonical_action_key` 循环检测 ← **coord-status 已有同类账本** |
| v1(8) | `step_ratio` | 步数/上限（任务预算） |
| v1(8) | `screen_unchanged` | **截图 diff**（PrintWindow 捕获已有） |
| v2(+3) | `has_visible_plan` / `plan_age_norm` / `slow_budget_used_ratio` | handoff pack 年龄 / 路线耗尽配额（`held_by:ROUTE_EXHAUSTED` 同构） |
| v3(+3) | `proposes_terminal` / `recent_slow_failure_rate` / `steps_since_last_progress` | target_cooldown 只数 FAILED / **verified_progress**（证据门控） |

配套机制：`calibrated_threshold(scores, target_rate)` 按目标慢通道率校准 top-k 阈值；`gate_trigger` 三模式含 `sampled_gate`（**种子=seed:task:step 的确定性采样**——可复现，不是真随机）。

→ **AEP 借鉴（用户指示的"小模型辅助当值指挥 agent"的技术骨架）**：这套特征就是顾问位的**提醒引擎**——无需任何权重即可实现规则版（"你已 loop_count=4、屏幕未变、op_entropy 高 → 建议停下取证/升级慢通道/交接人类"）；小模型（如量化 4B）在此骨架上做自然语言化的提醒与计划校对，**顾问位、非执行位**（只读、非权威、证据门控——与既有 advisory shadow 纪律一致）。`intervention_features`（近 5 次拒绝率 + 距上次验证进度的步数）可直接映射到任务账本。

## P3 无损方言投影层：任意 CUA 后端的 adapter 契约

`src/skycua/serving/actions.py`：两个 native 方言 + fast 词汇表 → 统一 `AtomicAction`/`ActionPlan` 的**无损投影**；别名归一（`PressKey→key`、`Goto→goto`…）；typing_events 处理换行/物理回车。

→ **AEP 借鉴**：视觉执行 provider 的接入契约应该是**方言无关**的——SkyCUA/UI-TARS/Agent S/未来任何 CUA 都投影到统一原子动作集，再由 AEP 执行器（UIA 命中走 UIA，否则 osinput SendInput）执行。这正是 `DESKTOP_MCP_PROVIDERS.md` 调度表的扩展方向。

## P4 执行后才记录的会话契约（与 AEP 纪律同构）

`examples/predict.py`：`Session` 只在**应用执行动作之后**才把该轮写进 history（pending 模式 + feedback 参数）；`route.accepted`（fast/native）逐轮可见；`stall` 显式告知"屏幕没动"。
→ 与 AEP「读到≠ACK、真发后不重放、证据才关单」完全同构。借词：**执行先于记录，反馈随记录**。

## P5 归一化坐标与终态语义

- 坐标 0-999 双轴归一化（`ACTION_TEMPLATE`）——分辨率/DPI 无关，执行器适配只剩一次线性映射。
- 终态：`finished / infeasible / needs_user(CallUser) / grounding_refusal`——**"needs_user" 是一等公民**，与 AEP 证据门控交接人类（显式升级而非静默失败）同构；`fail`/`infeasible` 显式入账（不吞失败）。

## P6 慢路径计划回传与视觉复用

`slow_plan_handoff` 配置位；`fast_think_max_tokens=384`（慢路径产物被压缩为短计划交回快路径）；`max_images=3` + `recent_history_frames=2` + 跨轮复用视觉特征。
→ 与 AEP digest-first handoff、快照注入纪律同构；"短计划长执行"可作为小模型顾问的输出格式约束（提醒必须短、可执行、可校验）。

## 同类开源先进项目横扫（2026-2027 场，均待按需深研）

| 项目 | 关键点 | 可借鉴 |
| --- | --- | --- |
| Agent S / S3（simular-ai，Apache-2.0） | ACI 把高级动作翻译为 PyAutoGUI；**bBoN 行为 Best-of-N + 自评择优**，Agent S3 在 OSWorld 首超人类（TMLR 2026） | bBoN 与 AEP"同题竞争+裁决规则"派工模式同构 |
| OpenCUA（港大 XLANG+月之暗面等） | 开源 CUA 框架与反思数据 | 反思轨迹数据格式 |
| UI-TARS-1.5-7B（开源权重） | grounding 小模型 | 快通道小模型候选之一 |
| OSWorld | PyAutoGUI 兼容原子动作空间 = 事实标准 | 统一动作集设计对齐它，生态兼容 |

## 结论

SkyCUA 的贡献可拆成四个**不依赖其权重**的可移植资产：①因式分解动作头思想，②think-gate 特征骨架（+校准阈值+确定性采样），③方言投影 adapter 模式，④执行后记录契约。它们共同构成「任意 CUA 后端 + 小模型顾问 + AEP 治理」的整合设计输入（见 `V0_8_3_REQUIREMENTS_DRAFT_20270102.md` C2/C6）。
