# v0.7.29 只读遥测采样与 TimesFM 2.5 顾问契约

来源：Google AI Mode 与 ChatGPT 对 TimesFM 引入 AEP 的交叉裁定（`CONDITIONAL GO`），共识落盘于主仓库 `.tools/TIMESFM_CONSULTATION_20261224.md`。

## 1. 定位与红线

TimesFM 不是 AEP 的“预测大脑”，也不进入 commander / executor / quota_failover / bounded_dispatch 的决策链。它是可选、独立、只读的风险提示实验层。

- 强制常量：`ADVISORY_ONLY=True`、`EXECUTION_AUTHORIZED=False`、`WRITES_LEDGER=False`、`MUTATES_STATE_MACHINE=False`、`TRIGGERS_DISPATCH=False`。
- 不改 `runtime/ledger.py`、不新增锁、不改 `ExecutionFenceContext`、不改现有状态机。
- 遥测采集与基线评估即使完全卸载 TimesFM 也独立可用。
- 第一版 CLI 根本不实现 `--auto-dispatch` / `--auto-checkpoint` / `--auto-failover` / `--apply-risk`。
- **IRAC 评审置信度校准：永久 NO-GO**。verdict 是离散逻辑状态，不是连续时间序列；如需校准应另建混淆矩阵 / Brier / ECE。

## 2. 阶段 A：只读遥测采样器（`telemetry_sampler.py`）

- 输入：协调根下只读文件（`runtime/aep-*.heartbeat.json`、`presence/agents/*.json`、`wake_log.jsonl`、`runtime/events.jsonl`、`delivery_audit*.jsonl`、`*budget*.json`）。
- 输出：仅向 `<coord_root>/telemetry/{samples,sampler_health}.jsonl` 追加，不修改任何 AEP 状态文件。
- 60s 时间桶，按 `(agent_id, metric)` 分组；`TelemetrySample` 含 `sample_time`、`observed_at`、`source_event_watermark`、`quality_flags`、`is_observed`、`inactive_gap`、`provider`、`delivery_mode`。
- **缺失≠0**：无观测则 `value=None` / `is_observed=False`；`inactive_gap` 显式掩码空闲窗口。
- **迟到事件不回写**：`event_ts < bucket_start` 的事件被排除并标 `LATE_EVENT_NOT_BACKFILLED`；`load_samples` 按 `sample_time` 去重、拒绝同一桶的后续改写。
- **采集器健康独立**：`sampler_health` 记录 `status`、`sources_scanned`、`sources_unreadable`、`clock_skew_suspect`；采集器停摆只判 `STALE_TELEMETRY`，绝不推断 Agent 停滞。

### 数据充足性阶梯

| 有效观测点数 | 阶段 | 允许动作 |
|---|---|---|
| `<32` | `INSUFFICIENT_HISTORY` | 仅采集，不预测、不下风险结论 |
| `32..127` | `SMOKE_ONLY` | 仅接口冒烟与基线，禁止风险结论 |
| `128..255` | `SHADOW_ELIGIBLE` | 允许 TimesFM shadow 推理 |
| `256..499` | `COMPARISON_ELIGIBLE` | 允许与 naive 基线比较 |
| `>=500` 且 `>=3` 个活动窗口 | `GO_ELIGIBLE` | 才允许讨论生产启用 GO |

### 基线评估（`forecast_baseline.py`）

`last_value` / `rolling_median` / `ewma` / `seasonal_naive`（仅在第一差分自相关有周期证据时启用，避免单调趋势被误判为周期）。滚动起点回测严格只用历史点，禁止未来泄漏；指标 MAE / MASE / Pinball Loss / P10~P90 覆盖率 / 区间宽度 / 误报率 / 提前量 / 推理延迟。

## 3. 阶段 B：TimesFM 2.5 只读顾问层（`timesfm_advisory.py` + `timesfm_worker.py`）

- 许可硬闸：只接受 `google/timesfm-2.5-200m-pytorch`（`Apache-2.0`）；任何 3.0 非商用权重路径/版本在下载或导入前直接 `LICENSE_VIOLATION_BLOCKED`。
- 环境隔离：项目专用 `.tools/timesfm-venv`（`AEP_TIMESFM_VENV_PYTHON` 可覆盖），禁止回退全局 Python；短命子进程 `-I -B` 两阶段行协议，启动预算 180s + 推理预算 10s，任一超时杀进程并降级统计基线。
- 输出契约 `aep-timesfm-advisory-v1`：`advisory_only=true`、`execution_started=false`、`execution_authorized=false`、`EVIDENCE_CLASS=MODEL_PREDICTION`（或 `STATISTICAL_BASELINE`）、`NOT_OBSERVED_FACT=true`、`NOT_EXECUTION_AUTHORITY=true`、`model_license=Apache-2.0`、`model_version=timesfm-2.5-200m`、`sample_steps`、`forecast_horizon`、`predictions`（p10/p50/p90）、`baseline_comparison`、`fallback_used`、`recommended_advisories`。
- 明确语义：P10~P90 是预测分布区间，**不是 90% 置信度、不是风险发生概率**；覆盖率须由 AEP 自己的历史回测验证。
- Fail-closed：`STALE_TELEMETRY`、`INSUFFICIENT_HISTORY`、`DATA_QUALITY_REJECTED`（任一缺失桶即拒绝推理，不插值）、`IRREGULAR_SERIES`、`DISTRIBUTION_SHIFT_SUSPECTED`、`MODEL_UNAVAILABLE`、`STARTUP_TIMEOUT`、`INFERENCE_TIMEOUT`、`INVALID_FORECAST`（NaN/Inf/分位数交叉）、`SNAPSHOT_MISMATCH`、`LICENSE_VIOLATION_BLOCKED`。
- 两层确定性风险信号：预测分布 + 独立健康信号，且只输出文本建议（过 safety gate 过滤命令形态字符串），绝不自动 checkpoint、failover 或派工。

## 3.5 阶段 C：消费端完整性证据链与缺失语义（双方复核闭合）

- **`forecast_artifact.py` / `ForecastArtifactEnvelope`**（ChatGPT AT13~AT18、AT25）：绑定 `source_snapshot_hash`、`model_weights_hash`、`model_revision`、`inference_config_hash`、`forecast_payload_hash`、`advisory_only`、`execution_authorized`、`max_age_seconds`，并支持消费者侧独立 HMAC 密钥（`envelope_hmac`）提供独立信任根，防止攻击者同时篡改 payload 与内部所有 Hash（AT25）。消费端**一次读取实际字节**，对同一份字节验证信封与 payload、来源快照、模型身份、配置哈希、用途与时效后，只返回带模块私有 token 的冻结 `ValidatedAdvisory` 类型；绝不采用“先算 Hash、关闭文件、再打开读取”的 TOCTOU 形态。`ValidatedAdvisory` 无法在消费模块外伪造，序列化后再读取必须重新验证。真实模型权重未绑定（`model_weights_hash=UNAVAILABLE`）时消费端拒绝，不把无权重哈希的报告当成可消费产物。
- **缺失桶语义**（ChatGPT AT19~AT21）：区分 `OBSERVATION_MISSING`（拒绝）、`INACTIVE_GAP`（语义段边界，不跨段预测）、`NO_EVENT_IN_WINDOW`（稀疏事件指标按指标语义排除、不补 0、不插值）。`segment_series` 按这三类边界及 `regime_key` 切段，只使用最后一段连续实测数据推理，并记录 `segment_start`/`segment_end`/`excluded_buckets`，不做任何线性/前向/均值插补。
- **Regime 隔离**（Google）：`regime_key = provider|delivery_mode` 进入样本与快照哈希；混合 regime 的序列直接 `REGIME_MIXED` 拒绝，防止切换投递通道造成分布突变污染预测。
- **Windows 子进程边界**（Google 补测 1~2）：子进程任意非零退出码（含 `0xC0000005` / CUDA error 早退）统一归类 `WORKER_CRASHED` 并降级 `STATISTICAL_BASELINE`，显式 `fallback_reason`；超时或崩溃时调用 Windows `taskkill.exe /PID <pid> /T /F` 级联清理，清理异常被安全吞掉且不掩盖原始降级结果。
- **超级用户提示**：Google 与 ChatGPT 均明确阶段 C 与“真实数据 Shadow 回测”分离；生产默认关闭 TimesFM 权重，仅启用纯标准库遥测采样与统计基线。

## 4. CLI

`coord-telemetry-forecast`：`status` / `audit` / `sample` / `export` / `baseline evaluate` / `timesfm forecast` / `report latest`。纳入 `coord-skill-manifest` 棘轮：148 个子命令 / 112 个有说明 / 36 个 undocumented ceiling，`in_sync=true`。

## 5. 生产启用门槛（未达成，默认关闭 TimesFM）

按时间先后切分、滚动起点回测、禁止未来泄漏；MASE 比最佳 naive 改善 ≥10%；P10~P90 实际覆盖率 80%~95%；同误报率下提前量优于确定性规则；Google 建议 ≥64 步真实序列显著优于 Naive/5 步滑动平均且 RTX 3090 单次推理 <3s。足够真实序列尚未采集完成，故本版不下载权重、不宣称 TimesFM 实测胜出。

## 6. 最终发版裁定与阶段 D 硬性准入（2026-12-24）

发版基准：`2da61bf`，Tag `v0.7.29`，Release `https://github.com/love530love/agent-evolution-protocol/releases/tag/v0.7.29`。
最终全量回归 `3900 passed / 17 skipped / 1279 subtests passed`、`PYTEST_EXIT=0`、零 fatal / 零 safe-delete；
`coord-skill-manifest check in_sync=true`（148/112/36）；CI 三条均 5/5 全绿：
main `51510821890`、tag `51510846081`、feature `51510811453`。

- **Google AI Mode 最终裁定：`PASS（Zero Blockers）`**，并补充阶段 D 四项硬性准入：
  1. 同一 `regime_key` 连续样本纯度：仅统计同一 `(agent_id, provider, delivery_mode)` 的连续非空有效观测桶，不得跨模型/跨投递通道拼接凑够 256 步；单一活动窗口内至少含连续 32 个无缺失采样步（TimesFM 单 patch 最小连续窗口）。
  2. 业务分布覆盖度：非零负载/有效交互桶占比 ≥20%，防止长期空闲序列拉低误差、掩盖高峰失真。
  3. 尾部与运维指标：阶段 D 对比报告必须输出 P90 漏报率（突增突破上界时未提前预警的比例）与有效提前量（分钟，<2 分钟对 checkpoint 无实际意义）。
  4. 净收益晋级红线：TimesFM 2.5 在尾部指标与 MASE 上相对最优统计基线（如 `ewma` / `rolling_median`）提升 ≥10%，且单次端到端推理延迟（含进程拉起）稳定 <5 秒，才允许生产保留开启；否则永久保持纯标准库统计基线为默认引擎。
- **ChatGPT 最终裁定：`正式发版验收 PASS / 发布状态 GO / 生产预测启用 NO-GO`**，确认 `NO_EXECUTOR_COUPLING`、HMAC 密钥未泄露、TimesFM 权重默认关闭；阶段 D 建议坚持 ≥1000 有效点、≥6 运行日、≥3 活动周期与滚动起点回测 + 置信区间。核心边界：「AEP 可以拥有预测能力，但预测能力不拥有执行权」。
- **共同 NO-GO**：TimesFM 2.5 生产启用、预测触发自动派工/接力/checkpoint/failover/状态机变更、IRAC 置信度校准使用 TimesFM（永久 NO-GO）。
- **独立追踪的技术债（不得用本版闭合冒充）**：v0.7.28 AT12 跨任务 Fence 重放、v0.7.28 IRAC AT13 评审结果消费时 Hash 二次验证（注意与 v0.7.29 Forecast AT13~AT18 非同一编号）、HMAC 密钥生命周期/轮换/撤销/版本标识/权限保护、Windows worker 清理竞态与 `WORKER_CLEANUP_INCOMPLETE`。
