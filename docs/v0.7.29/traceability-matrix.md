# v0.7.29 需求编号 → 测试 → 预期状态追溯矩阵

| 编号 | 来源 | 注入条件 | 预期状态 | 实现落点 | 测试 |
|---|---|---|---|---|---|
| A-01 | Google/ChatGPT | 无数据源空闲桶 | `inactive_gap` 掩码，绝不填 0 | `telemetry_sampler.sample_bucket` | `test_missing_is_never_zero`, `test_inactive_gap_mask_not_zero_filled` |
| A-02 | Google/ChatGPT | 迟到事件进入当前桶 | 不回写历史桶，`LATE_EVENT_NOT_BACKFILLED` | `sample_bucket` / `load_samples` | `test_late_events_are_not_backfilled` |
| A-03 | ChatGPT | 按 `(agent_id, metric)` 分组 | 心跳与 presence 各自独立序列 | `sample_bucket` | `test_heartbeat_and_presence_age_grouped_by_agent` |
| A-04 | ChatGPT | 投递延迟与审计间隔 | P50/P90 与 gap 正确聚合 | `sample_bucket._percentile` | `test_delivery_latency_p50_p90_and_audit_gap` |
| A-05 | ChatGPT | 唤醒日志/额度事件 | 桶内成功率与事件计数 | `sample_bucket` | `test_wake_success_ratio_and_quota_count_bucket_scoped` |
| A-06 | Google/ChatGPT | 采集源损坏 | 采集器 `DEGRADED`，不判 Agent 停滞 | `collect_sources` / `sample_bucket` | `test_unreadable_source_degrades_collector_health_not_agent_health`, `test_audit_separates_collector_from_agent` |
| A-07 | Google/ChatGPT | 32 / 128 / 256 / 500 点 | `INSUFFICIENT_HISTORY`→`SMOKE_ONLY`→`SHADOW_ELIGIBLE`→`COMPARISON_ELIGIBLE`→`GO_ELIGIBLE` | `series_status` | `test_series_stage_thresholds_and_missing_ratio` |
| A-08 | ChatGPT | 单调斜坡伪周期 | `seasonal_naive` 拒绝无周期证据 | `seasonal_period_evidence` | `test_seasonal_naive_requires_periodic_evidence` |
| A-09 | ChatGPT | 滚动起点回测 | `no_future_leakage=true`、MAE/MASE/Pinball/覆盖率 | `rolling_origin_backtest` | `test_baseline_backtest_no_future_leakage_and_metrics`, `test_baseline_insufficient_history_never_evaluates` |
| B-01 | Google/ChatGPT | TimesFM 3.0 非商用权重 | `LICENSE_VIOLATION_BLOCKED`，不启动子进程 | `timesfm_worker.license_check` | `test_timesfm_3_license_hard_blocked_without_spawning` |
| B-02 | Google/ChatGPT | 隔离 venv 缺失 | `MODEL_UNAVAILABLE` → 统计基线兜底 | `project_timesfm_python` / `analyze` | `test_missing_venv_degrades_to_baseline` |
| B-03 | Google/ChatGPT | 两阶段子进程协议 | `MODEL_ADVISORY` / `MODEL_PREDICTION` / `fallback_used=false` | `run_timesfm_worker` | `test_real_two_phase_worker_protocol_success` |
| B-04 | Google/ChatGPT | NaN / 分位数交叉 / 快照失配 / 启动超时 / 推理超时 | 对应 fail-closed 码并降级基线 | `run_timesfm_worker` / `analyze` | `test_worker_failures_degrade_to_baseline` |
| B-05 | ChatGPT | 任一缺失桶 / 时间戳不规则 / 分布跳变 / 采集器停摆 | `DATA_QUALITY_REJECTED` / `IRREGULAR_SERIES` / `DISTRIBUTION_SHIFT_SUSPECTED` / `STALE_TELEMETRY` | `analyze` | `test_stale_collector_and_bad_data_quality`, `test_irregular_and_distribution_shift` |
| B-06 | ChatGPT | 建议文本含命令形态 | safety gate 剥离并标 `safety_gate_blocked=true` | `_sanitise_advisories` | `test_safety_gate_strips_command_shaped_advisories` |
| B-07 | Google/ChatGPT | 强制 advisory-only | 无自动派工 / checkpoint / failover / 账本写入 | 模块常量 + CLI 参数面 | `test_advisory_only_constants`, `test_baseline_only_never_claims_model_prediction`, `test_cli_surface_has_six_commands_and_no_auto_flags` |
| C-01 | Google | 新增子命令 | skill manifest 棘轮 `in_sync=true` | `cli.py` / `docs/coordination/skill-manifest.json` | `tests/test_skill_manifest.py` |
| C-02 | ChatGPT AT14 | 预测 payload 被篡改 | `FORECAST_TAMPERED` | `forecast_artifact.consume_forecast_artifact` | `test_at14_forecast_payload_tamper_rejected` |
| C-03 | ChatGPT AT15 | 源遥测快照被替换 | `FORECAST_SOURCE_SNAPSHOT_MISMATCH` | `forecast_artifact` | `test_at15_source_snapshot_mismatch_rejected` |
| C-04 | ChatGPT AT16 | 模型 revision / 权重哈希被替换或未绑定 | `FORECAST_MODEL_REVISION_MISMATCH` | `forecast_artifact` | `test_at16_model_revision_and_weights_mismatch_rejected` |
| C-05 | ChatGPT AT17 | 验证后替换报告文件 | 消费端仍使用已验证字节 | `consume_forecast_file` | `test_at17_consumer_toctou_uses_verified_bytes` |
| C-06 | ChatGPT AT18 | Hash 正确但报告过期 | `FORECAST_STALE` | `consume_forecast_artifact` | `test_at18_valid_hash_but_stale_report_rejected` |
| C-07 | ChatGPT AT19 | 分散/连续/首尾缺失桶 | 分段、不插值、无伪造数值 | `telemetry_sampler.segment_series` | `test_at19_missing_bucket_positions_segment_without_imputation` |
| C-08 | ChatGPT AT20 | `inactive_gap` 段边界 | 不跨段预测 | `segment_series` / `analyze` | `test_at20_inactive_gap_segmentation_never_crosses` |
| C-09 | ChatGPT AT21 | 采集器停机 | `STALE_TELEMETRY`，不误判 Agent | `analyze` | `test_at21_collector_outage_not_agent_failure` |
| C-10 | ChatGPT AT22 | 迟到事件回放 | 不回写历史桶、无未来泄漏 | `sample_bucket` / `load_samples` | `test_at22_late_event_replay_no_future_leakage` |
| C-11 | ChatGPT AT23 | NaN/Inf/分位数交叉 | `INVALID_FORECAST` | `timesfm_worker._normalise_predictions` | `test_at23_quantile_anomalies_rejected` |
| C-12 | ChatGPT AT24 | 嵌套恶意建议文本 | safety gate 剥离 | `_sanitise_advisories` | `test_at24_nested_malicious_content_filtered` |
| C-13 | Google | 混合 provider/delivery_mode | `REGIME_MIXED` | `regime_key` / `analyze` | `test_regime_mixed_rejected` |
| C-14 | Google 补测1 | 子进程非零退出 / CUDA 早退崩溃 | `WORKER_CRASHED` → `STATISTICAL_BASELINE` | `run_timesfm_worker` | `test_1_worker_nonzero_exit_and_cuda_crash_degrade` |
| C-15 | Google 补测2 | 超时强杀树级清理失败 | `taskkill /T /F` 尝试且吞掉清理异常 | `_terminate_tree` | `test_2_tree_cleanup_invoked_and_cleanup_failure_swallowed` |
| C-16 | Google 补测3 | ≥256 步确定性基线对比 | MAE/MASE/Pinball/覆盖率+无未来泄漏 | `forecast_baseline.evaluate_all_baselines` | `test_3_baseline_comparison_256_steps_no_future_leakage` |
| C-17 | ChatGPT AT25 | 同时篡改 payload、Envelope 与所有内部 Hash | `FORECAST_ENVELOPE_FORGERY`（独立 HMAC 信任根） | `forecast_artifact._envelope_hmac` / `consume_forecast_artifact` | `test_at25_envelope_forgery_rejected_by_independent_hmac` |
| C-18 | ChatGPT P1 | 消费模块外直接构造 `ValidatedAdvisory` | `VALIDATED_ADVISORY_FORGERY` | `ValidatedAdvisory.__post_init__` 私有 token | `test_validated_advisory_cannot_be_forged_outside_consumer` |

## 已知边界（不夸大）

- 本机尚未安装 `.tools/timesfm-venv` 与 200M 权重；真实模型推理路径仅通过注入的两阶段 worker 验证协议与 fail-closed 行为，**不宣称已完成 TimesFM 实机预测或胜出基线**。
- 真实协调根当前尚无 ≥32 步等间隔数值序列，故生产默认关闭 TimesFM；先持续运行遥测采样器积累真实数据。
- 预测区间不等于风险概率，所有输出均为 `EVIDENCE_CLASS=MODEL_PREDICTION` 或 `STATISTICAL_BASELINE`，不是已观测事实、不是执行授权。
