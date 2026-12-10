# Lumine2 评估：能不能进 AEP 的桌面驱动层

> 评估对象：Lumine2（开源游戏 AI 智能体，看屏幕 + 系统级键鼠，单卡实时）
> 评估问题：**它能不能替代或补强 AEP 现在"UIA 树 + OCR"的桌面驱动层？**
> 本机基线：RTX 3090 24GB（SM86）/ WSL2 Ubuntu / CUDA 13.0 / Python 3.13.18 / torch 2.12.0+cu130
> 结论先行：**不能替代，SASH 记忆机制值得吸收，视觉驱动路线在 3090 上不是"慢"而是"编译不过"。**
> 实测状态：安装链路已真跑；`check_install --smoke` 与仓库自带测试已真跑；
> 权重加载与每步耗时**未测**，理由写在 §6，不粉饰。

---

## 1. 它是什么（区分"文章声称"与"已核实"）

**文章把两个仓库混为一谈**：CSDN 那篇给的是**模型权重仓库**（`hf_mirrors/LumineResearch/Lumine2`），
里面只有 `config.json` / `*.safetensors` / `chat_template.jinja`，**没有 `server/` 和 `client/`**。
`cd server` / `bash install.sh` 那五条命令来自**代码仓库** `github.com/LumineResearch/Lumine2`。
按文章直接执行会在第二步就失败。

| 项 | 已核实（来自仓库 README + 本机 config.json） | 状态 |
| --- | --- | --- |
| 基座 | **Qwen3.5-9B，混合架构**：32 层中 **8 层全注意力 + 24 层 Gated DeltaNet**（`full_attention_interval=4`） | ✅ 本机 `config.json` 读取 |
| 注意力头 | 16 Q heads / **4 KV heads**，`head_dim=256` | ✅ 同上 |
| 视觉塔 | 27 层，hidden 1152，patch 16，spatial_merge 2 | ✅ 同上 |
| 词表 | 248320，新增 5 个特殊 token | ✅ 同上 |
| 感知 | 5 Hz 截 720p | 文章/README |
| 动作 | 每 200 ms 一组；`dx dy wheel` + 6 个 33 ms 按键切片（30 Hz）；85 键词表 | 文章/README |
| 上下文 | 128K = 最多 120 帧（24 秒）+ 15 个推理片段 | 文章/README |
| 模式 | Adaptive Thinking（默认）/ Instant；每步**第一个 token** 决定模式 | 文章/README |
| 强制思考 | 连续 119 步没思考则服务端强制触发一次，下窗不会溢出 | 文章/README |
| 实测性能 | 与《原神》共用一张 **RTX 5090 D v2**，平均 136 ms/步，峰值 14.1 GB | 文章/README |
| 代码规模 | 源码树 **7.0 MB**（不含 `.git`/`.venv`/`.install-cache`），其中 `server/` **5.4 MB**，`.git` **2.6 MB** | ✅ 本机 `du` 实测 |

**两处需要指出的事实错误**（说明该文是二手转述，不能当硬件预算依据）：

1. 文章称"消费级 RTX 5090（24 GB）"——RTX 5090 是 **32 GB GDDR7**；文章又写"5090 D v2"，那是中国特供型号。
2. 文章说"同卡跑《赛博朋克 2077》"，README 写的是"与**《原神》**共用一张卡"。《赛博朋克 2077》是**通关**成绩，不是同卡实时测试的场景。

---

## 2. 它和 AEP 的重叠面在哪

AEP 现在驱动桌面客户端靠两套东西：

| 路径 | 实现 | 已知边界 |
| --- | --- | --- |
| UIA 树 | `coordination/uia3.py`（`transport: uia`） | 目标必须有可枚举的 UIA 树。**WorkBuddy / WorkBuddy AI 没有**，只能退 OCR |
| OCR 兜底 | `coordination/ui_fallback.py`（`transport: ocr`） | 必须给精确 `composer_hint`；中文/CJK 字形会丢；后台截图未验证时会 `ocr_skipped` |

Lumine2 走的是第三条路：**纯视觉 + 系统级键鼠**，完全不需要树。这正好命中 AEP 的已知墙——"目标没有 UIA 树"。

所以问题不是"它好不好"，而是三个更硬的问题：**显存够不够、延迟够不够、安全模型能不能接受**。

---

## 3. 硬件可行性：官方脚本直接拒绝 3090

### 3.1 硬门槛（这是本机跑不起来的直接原因，不是估算）

`server/install.sh` 在依赖装完之后做最后一道检查：

```bash
GPU_ARCH=$("$PYTHON" -c 'import torch; m,n=torch.cuda.get_device_capability(); print(f"{m}{n}")')
if [[ "$GPU_ARCH" == 90 ]]; then
    # Hopper 额外装 FA3
elif [[ "$GPU_ARCH" != 120 ]]; then
    fail "Automatic setup targets SM120 / SM90; detected SM$GPU_ARCH. ..."
fi
```

**3090 = SM86 → `install.sh` 直接 `fail`。** 官方只支持 SM120（5090）和 SM90（H100）。
这不是"慢一点"，是脚本层面拒绝安装。

代码里没有对 Ampere 的硬编码拒绝（`arch_profile.py` 用 `probe_fp8_mm_supported()` 运行时探测），
所以绕过脚本后**能装上**——但装完撞上一堵更硬的墙，见 §3.5。

### 3.2 缺的不是显存，是 FP8

| | RTX 3090 (Ampere, SM86) | RTX 5090 (Blackwell, SM120) |
| --- | --- | --- |
| 显存 | 24 GB GDDR6X | 32 GB GDDR7 |
| 带宽 | 936 GB/s | 1792 GB/s |
| **FP8 张量核心（E4M3 MMA）** | **无**（ISA 只有 E4M3-bias15 / E5M2） | **原生 E4M3** |
| FP8 Triton 内核 | **编译不出**（`fp8e4nv not supported`，实测） | 默认 |
| FP8 当存储类型 | 可用（纯 PyTorch cast） | 可用 |

Lumine2 服务端默认 **paged split-KV FP8 attention**，且视觉塔无条件走 Triton FP8 量化。
`KV_CACHE_DTYPE` 确实可以选 `bf16`（走 `ContigBF16Backend`，其 decode 用的
`flash_attn_with_kvcache` 在本机 portable 实现下已实测通过），但**视觉塔那几处 FP8 调用没有开关**。
所以 3090 上不是"显存翻倍、吞吐减半"，而是视觉塔起不来——**文章那套 14.1 GB 峰值与 136 ms/步的前提都不成立**。

### 3.3 显存账（BF16，3090，按本机 `config.json` 精算）

好消息：这个模型**不是 32 层全注意力**，只有 8 层需要 KV cache，其余 24 层是 Gated DeltaNet 的固定循环状态。
所以 KV cache 比我最初的估算小 4 倍。

| 项 | 计算 | 结果 |
| --- | --- | --- |
| 权重 | 4 分片 BF16 | **19.3 GB** |
| KV cache / token | 2 × 4 KV heads × 256 dim × 2 B × 8 层 | **32 KB** |
| KV cache / 128K token | 131072 × 32 KB | **4.0 GB** |
| 线性注意力状态 | 24 层 × 32 heads × 128 × 128 × 4 B | ~0.05 GB（可忽略） |
| **合计（128K 满上下文）** | 19.3 + 4.0 | **≈ 23.3 GB** |
| 3090 剩余给游戏 | 24 − 23.3 | **0.7 GB** |

**结论一：同卡跑游戏 + 模型，3090 不可能。** 满上下文时只剩 0.7 GB，任何 3A 游戏都要 8–10 GB。
**结论二：不同卡（这台跑模型、另一台跑游戏）可以加载**，128K 满上下文约 23.3 GB，几乎顶满 24 GB，
实际必须把上下文压到 SASH 的默认窗口（15 片段 + 120 帧）才安全。

### 3.4 延迟账

带宽差 ~1.9 倍，decode 阶段是带宽瓶颈，所以：

- 5090 D v2：136 ms/步（README 实测）
- 3090：**估 250–350 ms/步**（≈136 × 1.9，未计 FP8 缺失的额外损失）

AEP 的投递不需要 200 ms 级响应（一次派工是秒级到分钟级），**延迟不是 AEP 的硬约束**。
但"游戏实时性"这个卖点在 3090 上确实没了。

⚠️ 这个估算是**上界意义上的空算**：§3.5 实测证明视觉塔在 SM86 上根本起不来，
所以"3090 每步 250–350 ms"是一个到不了的数。留在这里只是说明"即使能跑也不快"。

### 3.5 绕过脚本后撞上的真墙：Ampere 的 ISA 里没有 E4M3

这一节全部是本机实测（RTX 3090 / WSL2 Ubuntu / torch 2.12.0+cu130 / Triton 3.7.0），不是估算。

绕过 `install.sh` 的 `GPU_ARCH` 闸门、跳过 `flash-attn` 与 `causal-conv1d` 两个源码编译包
（两者都有回退：`flash-attn` 只在 `ATTENTION_BACKEND=fa2` 时导入，`causal_conv1d` 有
`sash/kernels/causal_conv1d_triton.py`），安装本身顺利：

| 步骤 | 结果 |
| --- | --- |
| `pip install --no-deps -e .` | ✅ `sash-0.1.0` 可编辑安装成功（纯 Python，`.cu` 是运行时 JIT 编译，不是安装期） |
| 其余依赖（除 flash-attn / causal-conv1d） | ✅ 全部装上 |
| `check_install --imports-only` | ✅ 退出正常，自动选中 `ATTENTION_BACKEND=portable` |
| `check_install --smoke` | ❌ **`CompilationError`** |
| 仓库自带测试 `pytest tests/` | **43 failed / 221 passed / 21 skipped** |

失败信息只有一类，出现 **86 次**（30 次带原始 ValueError）：

```
ValueError("type fp8e4nv not supported in this architecture.
            The supported fp8 dtypes are ('fp8e4b15', 'fp8e5')")
```

`fp8e4nv` 是 NVIDIA 的 OCP **E4M3FN**。Ampere（SM86）的指令集里**根本没有 E4M3**，
只有 `fp8e4b15`（bias-15 变体）和 `fp8e5`（E5M2）。所以这不是"慢"，是 **Triton 内核编译不出来**。

**关键区分：FP8 当存储类型可以，当 Triton 计算类型不行。** 本机直接探测：

| 路径 | 实现 | SM86 结果 |
| --- | --- | --- |
| `engine.fp8_quant_act` | 纯 PyTorch（`.to(torch.float8_e4m3fn)`） | ✅ 产出 `float8_e4m3fn` |
| `engine.fp8_linear_tensor` | 有 BF16 回退（`F.linear(x.to(DTYPE) * scale, w.to(DTYPE))`） | ✅ 可走 |
| `engine.fp8_quant_tensor` | Triton 内核 `_fp8_quant_apply_kernel` | ❌ `CompilationError` |

**这条区分决定了它连"能跑但慢"都做不到。** 视觉塔的 `_vit_block`（`engine.py:1391`）与
spatial merge（`engine.py:1439/1441`）**无条件**调用 `fp8_quant_tensor`，没有 `_SUPPORTS_FP8_MM` 守卫。
Lumine2 的输入通道就是"看屏幕"，视觉塔起不来 = 模型失去唯一输入。

补充一个反向证据：作者自己写的 `test_use_tens_f32_fp8_false_when_fp8_mm_unsupported`
（测的正是"无 FP8 MMA"回退分支）在本机也失败，卡在同一处 `fp8_quant_tensor` 编译。
说明**这条回退路径没有被作者在真机上验证过**——`supports_fp8_mm=False` 只被用来关掉
`torch._scaled_mm`，并没有把 Triton FP8 内核一并关掉。

再补一条：`check_install --smoke` 第 355 行**无条件**调用 `fused_decode_attn_fp8_paged`，
与 `KV_CACHE_DTYPE` 无关。所以 `KV_CACHE_DTYPE=bf16` 并不能让 smoke 通过——
这个检查器本身在 SM86 上永远不可能绿。别把它的红当成"引擎坏了"的唯一证据。

---

## 4. 能不能进 AEP 的驱动层：逐条对照

| 判据 | Lumine2 | AEP 的要求 | 判定 |
| --- | --- | --- | --- |
| 目标无 UIA 树时可用 | 纯视觉，可以 | 需要（WorkBuddy 无树） | ✅ 优势 |
| 输出可被验证 | 键鼠动作，**无回执** | 必须能证明"发出去了"（`AGENT_ACK` / UIA 转写回读） | ❌ **硬伤** |
| 精确定位控件 | 靠坐标 + 模型判断 | 需要"点这一个发送按钮，不是那个" | ❌ 不稳 |
| 无人值守 | 官方要求**全程有人看护** | 目标是无人值守派工 | ❌ **冲突** |
| 动作可审计 | 85 键词表 + 每游戏提示词 | 需要 per-order 可复算的动作记录 | ⚠️ 需改造 |
| 运行时自足 | 需 WSL2 + Linux 服务端 + 19.3GB 权重 | 禁止外部运行时（`coord-runtime --strict`） | ❌ 违反约束 |
| 显存/机器成本 | 单卡 24GB 起 | 当前机器还要跑别的 | ⚠️ 独占 |

**最致命的是"输出可被验证"这一条。** AEP 的全部纪律建立在"投递 ≠ 送达"上：
只有 `VERIFIED` / `AGENT_ACK` 关单，`DEPOSITED` / `MESSAGE_VISIBLE` 都不算。
Lumine2 发的是**系统级键鼠**，它不知道按下去之后对方有没有收到——这恰好是 AEP 明确拒绝的那一类证据。

**结论：Lumine2 不能进 AEP 的投递链路。** 它可以当"探索/兜底"手段（比如目标客户端既无 UIA 树、OCR 又失败时，人工看护下试一次），但不能作为可关单的通道。

---

## 5. 安全模型冲突（这条不能靠工程绕过）

文章自己的安全须知：

1. 发的是**真实系统级输入**，不局限于游戏窗口；
2. **全程保持有人看护**；
3. 仅限研究、单人游戏、游戏测试。

而 AEP 的常驻执行器是**无人值守**的（`AEP-Elevated-Executor` 计划任务，实测三次无人点击派工）。
把"真实系统级输入 + 无回执 + 无人看护"三者叠在一起，等于给一个不知道自己在点什么的东西发了全局键鼠权限。

这不是"加个开关"能解决的，是**能力与纪律不匹配**。

---

## 6. 实测（3090 / WSL2）

环境：`NVIDIA GeForce RTX 3090 24576 MiB`（WSL 内同样可见）/ Ubuntu / CUDA 13.0 / Python 3.13.18 /
torch 2.12.0+cu130 / Triton 3.7.0 / `torch.cuda.get_device_capability() == (8, 6)`。

| 项 | 实测值 | 与文章对照 |
| --- | --- | --- |
| 仓库可达 | ✅ `git clone` 成功；源码树 7.0 MB、`server/` 5.4 MB、`.git` 2.6 MB | 文章未给代码仓库地址 |
| 服务端安装 | ⚠️ 官方脚本拒绝（`detected SM86`）；**绕过闸门后装得上**，见 §3.5 | 文章默认 5090/5090D |
| `check_install --imports-only` | ✅ 通过，自动选 `ATTENTION_BACKEND=portable` | — |
| `check_install --smoke` | ❌ `CompilationError`：`fp8e4nv not supported in this architecture` | — |
| 仓库自带测试 | **43 failed / 221 passed / 21 skipped**，失败全在 FP8 内核与 SM90 专属用例 | — |
| 权重加载 | **未做**（见下方说明） | 19.3 GB BF16 |
| 显存峰值 | **未测** | 文章 14.1 GB（FP8） |
| 每步耗时 | **未测** | 文章 136 ms（5090） |
| API 可达 | **未做**（引擎无法启动） | OpenAI 兼容 |

**为什么没有下载 19.3 GB 权重。** 这不是省事，是下载了也得不到新信息：

- 视觉塔是模型**唯一**的输入通道，而 `vit_forward` → `_vit_forward_eager` → `_vit_block`
  的每条路径都无条件调用 `fp8_quant_tensor`，`engine.py` 里**不存在** BF16 视觉塔。
- 该原语在 SM86 上编译失败（§3.5 已单独探测证实，不是从别的失败里推断的）。
- 所以 `ex.warmup()` 或第一个带图请求必然失败，与权重是否下载无关。

**已实测通过的部分**（`pytest tests/test_arch_profile.py tests/test_kv_backend_bf16.py
tests/test_portable_kernels.py` → 24 passed / 1 skipped）：

- `FlashAttentionTests::test_real_flash_attention_matches_reference` — portable 注意力与参考实现对拍
- `PortableAttentionTests::test_kvcache_correctness_and_cuda_graph` — **CUDA graph 捕获在 SM86 上可用**
- `PortableAttentionTests::test_prefill_and_vit_sdpa_and_triton`
- `test_kv_backend_bf16.py` 全部 — `ContigBF16Backend` 的 KV 路径成立

也就是说：**BF16 KV + portable attention + CUDA graph 这条链路在 Ampere 上是通的**，
挡住它的是视觉塔与 MTP 草稿头里那几处没有开关的 Triton FP8 调用。这个区分对"要不要投人力改"
很重要——不是"Ampere 完全不支持"，而是"支持到一半，缺的那一半正好是输入端"。

**一个 WSL 环境坑（会影响复现）。** `wsl -d Ubuntu -- bash -c 'cmd; echo $?'` 在本机
**不会**把 `$?` 传出来：`false`、`raise SystemExit(7)` 都报 `0`，只有
`wsl -d Ubuntu -- false` 才返回 1。任何靠退出码判断 WSL 内成败的脚本都会假绿。
判据要用产物（日志里的哨兵串 / JSON 字段），不要用退出码。

---

## 7. 值得吸收的：SASH 双时间尺度记忆

这是全文对我们最有价值的部分，而且**不需要引入它的任何运行时**。

SASH（滑动-锯齿混合）的两个窗：

- **上窗（片段历史，滑动）**：最多 15 个"推理片段"，每段记录模型思考时的画面、想法、动作；满了让最旧的滑出。
- **下窗（近期历史，锯齿）**：每 200 ms 追加一轮"画面-动作"，最多 120 轮（24 秒）。
- **晋升规则**：模型一"思考"，这一步就晋升为上窗的新片段，**下窗瞬间清空重置**。

效果：**上下文有上限，时长没有上限**——永远同时看到"最近 24 秒的完整细节 + 过去几分钟的关键决策"。

AEP 的对应问题一模一样，但现在的做法是粗暴截断：

```python
# route_state.py:115
summaries = [... for event in checkpoints[-3:]]
```

`checkpoints[-3:]` 意味着**早于最后 3 条的决策直接消失**，而 `events` 又是全量读入。于是路由拿到的上下文是"3 条决策 + 全部原始事件"——既没有上限保证，又丢了历史决策。

SASH 给出的正确形状是：

| SASH | AEP 对应物 |
| --- | --- |
| 上窗（15 个推理片段） | 最近 **15** 个 checkpoint（决策片段），超出则最旧的滑出 |
| 下窗（120 轮画面-动作） | 自最后一个 checkpoint 之后的原始事件，上限 **120** 条 |
| "思考"= 晋升边界 | **写 checkpoint 的那一刻** |
| 下窗清空 | 已被 checkpoint 概括的事件不再重复进上下文（**不删除**） |

落地设计见 `docs/SASH_MEMORY_FOR_AEP.zh-CN.md`（本评估的产出物之一）。

---

## 8. 结论

1. **不进投递链路。** 无回执 + 真实系统级输入 + 要求人看护，与 AEP "只有 ACK 关单"和"无人值守"两条硬纪律直接冲突。
2. **不进运行时。** 19.3 GB 权重 + WSL2 服务端，违反运行时自足约束。
3. **3090 跑不动，根因是 ISA 不是显存。** Ampere 没有 E4M3，视觉塔的 Triton FP8 内核编译不出来
   （实测 86 次 `CompilationError`）。BF16 KV + portable attention + CUDA graph 这条链路反而是通的——
   缺的那一半正好在输入端。同卡跑游戏不可能；异卡也只能跑到"没有视觉"的半残状态。
4. **吸收 SASH。** 这是纯设计层面的收益，零运行时成本，且正好修掉 `checkpoints[-3:]` 的信息丢失。
5. **可作为"最后手段"保留。** 当目标既无 UIA 树、OCR 也失败时，在**人工看护 + 专用机 + 5090/H100** 前提下可以试，
   但结果必须标为 `UNVERIFIED`，不得关单。换到 3090 上连这个退路都没有。

---

## 9. 未验证的部分（不要当成已知）

- 文章的战绩数字（23.7 小时通关等）全部来自转述，未独立复核。
- "Qwen3.5-9B" 这个模型标识未核实。
- **3090 上的真实每步耗时、显存峰值：没测到。** 不是没跑，是视觉塔先挂在编译期（§3.5），
  引擎起不到能计时的状态。第 3.3/3.4 节的数字是**估算**，已标注推导方式。
- 权重加载与 API 端点**未验证**：理由见 §6"为什么没有下载 19.3 GB 权重"。
- 纯视觉在**办公类 Electron 客户端**（qoder / WorkBuddy）上的实际成功率**完全没有数据**——游戏画面有强视觉反馈，聊天窗口没有。
- 本文所有"能/不能"结论都限定在 **RTX 3090 / SM86**。在 SM90 或 SM120 上，
  上述 FP8 失败不成立，需要另测。
