# 多厂商多 Agent 就绪加固（v0.8.0，R19）

本版新增三项离线、纯标准库、确定性的治理工具，用于支撑多厂商多 Agent 协作下的模型准入、评审分块传输与材料交接。所有工具不发起网络请求，不新增生产自动派工、自动合码或自动发布能力；模型准入仅表示允许进入受控 advisory 路径，不等于生产执行授权。

## 1. 精确配置元组模型准入（`coord-model-admission`）

- 模块：`agent_evolution_protocol.coordination.model_admission`
- Schema：注册表 `aep-model-admission-v1`，判定 `aep-model-admission-verdict-v1`
- 精确元组（全部必填）：`provider, model_id, model_version, quant, enable_thinking, max_tokens, temperature, prompt_profile_sha256, model_artifact_sha256`（最后一项可为 `null`，缺失仍视为结构错误）。
- 严格校验：`enable_thinking` 必须是 `bool`；`max_tokens` 必须是 `int` 且大于 0（拒绝 `bool` 伪装）；`temperature` 必须有限并归一化为 `float`（`0` 与 `0.0` 等价且摘要一致）；SHA-256 字段必须为 64 位小写 hex；未知/缺失字段、重复 `admission_id`、多条匹配或 admitted/revoked 冲突一律 fail-closed；JSON 解析统一拒绝重复对象键。
- 基线注册表：`config/model_admission.json`（基于 2026-12-27 本地 Qwen3 0.6B/4B 评测）。仅 Qwen3-4B `thinking=true, max_tokens=512, temperature=0.0` 为 `admitted`；4B `thinking=true, max_tokens=120`、4B `thinking=false, max_tokens=120` 与全部 0.6B 配置为 `revoked` 并记录原因。
- 路由集成：
  - 纯规则路径（无 proposer）不需要注册表。
  - `routing.classify_intent_with_proposal` 传入 proposer 时默认 fail-closed：缺少 `admission_registry` 或 `model_config` 返回 `proposer-not-admitted:missing_registry|missing_model_config`，proposer 调用次数为 0；公共 API 不提供任何未准入绕过开关，离线评测/旧测试只能调用独立的私有 helper `routing._classify_intent_with_unadmitted_proposal`（生产 CLI 不引用，AST 测试守卫）。
  - `routing.classify_intent_with_admitted_proposal` 为生产路径：`propose_factory(normalized_config)` 必须返回 `(propose, request_config)`；宿主自行重新规范化并哈希 `request_config`，与准入元组不一致即 `proposer-config-mismatch` 且不调用 proposer。审计字段包含 `admission_id`、`config_digest`、`request_config_digest`、`runtime_evidence_digest`。
  - `routing_proposer.build_ollama_proposer_from_config` 为生产唯一入口，不接受 `ask` 或 `runtime_verifier` 注入（测试替身使用私有 `_build_ollama_proposer_from_config_with_hooks`）：强制 `provider=ollama`；`prompt_profile_sha256` 必须等于实际 `build_prompt()` 的 SHA-256；构造时以及**每次 `/api/chat` 推理前后**均用可信的 Ollama `/api/tags` 校验器精确匹配 `provider/model_id/model_version/quant/model_artifact_sha256`，并核对响应 `model` 字段；任一不符即 `proposer-runtime-binding-failed:<reason>`（含 `runtime_identity_changed`、`runtime_response_model_mismatch`），推理期绑定失败不会采纳 proposal；审计字段明确区分 `build_runtime_evidence_digest`（构造阶段）、`request_runtime_evidence_digest`（当次请求前置）、`request_post_runtime_evidence_digest`（当次请求后置，实际取得时）、当次有效 `runtime_evidence_digest`、`runtime_evidence_status` 与身份变化时的 `observed_runtime_evidence_digest`；任何失败路径都不会把构造阶段旧摘要冒充当次请求证据，但已实际观察到的前置/后置证据仍进入最终审计；`request_precheck_pending` 仅为内部瞬态，不出现在最终审计记录中。`model_version` 绑定的是 Ollama `modified_at` 标签快照，并非不可变权重证明，故采用逐请求前后夹逼来收敛 TOCTOU 窗口。
  - `aep route --propose` 必须同时提供 `--admission-registry` 与 `--model-config`；`--propose-model` 只做一致性校验，不能覆盖配置。
- CLI：
  ```bash
  aep coord-model-admission validate --registry config/model_admission.json
  aep coord-model-admission check --registry config/model_admission.json --config path/to/model_config.json
  ```
  退出码：0 准入/有效；1 拒绝或注册表/配置无效；2 用法错误。`--registry` 省略时依次取环境变量 `AEP_MODEL_ADMISSION_REGISTRY`、包源码相对仓库根 `config/model_admission.json`（不依赖当前工作目录）。

## 2. 评审分块传输状态机（`coord-review-state`）

- 模块：`agent_evolution_protocol.coordination.review_transport`
- Schema：`aep-review-transport-v1`
- 分块状态：`PENDING → SENT → ACKED` 或 `SENT → SUPERSEDED_BY_FINAL`；整体 `ACTIVE → FINALIZED`。
- 规则要点：
  - `init` 固定 `total_chunks=N`（1..10000），`mark_sent(k, chunk_sha256)` 仅接受 `1<=k<=N`；同块同摘要幂等，不同摘要拒绝 `conflicting_chunk_digest`。
  - `mark_acked(k, ack_text)` 要求块已 `SENT`，`ack_text` 去首尾空白后不超过 64 字符且必须与 `收到 k/N` 完全相等（否定/装饰文本如“未收到 1/2”一律 `invalid_ack`）；同 ACK 幂等，不同 ACK 拒绝 `conflicting_ack`。
  - `finalize_with_verdict(verdict_text, required_markers, min_chars=800)` 仅由宿主显式调用：要求全部块已发送（无 `PENDING`）、正文长度达标、`required_markers` 按顺序出现；通过后未 ACK 的 `SENT` 块标记 `SUPERSEDED_BY_FINAL` 并记录 `verdict_sha256`、`finalized_by=host-explicit-finalize`、`convergence_reason=host-accepted-complete-verdict`；相同裁决重复 finalize 幂等，不同裁决拒绝 `conflicting_final_verdict`。
  - 状态文件修改必须带 `--expected-revision`（缺失为用法错误退出码 2），在专用 `<state>.lock` 上使用 OS 排他锁串行化“读→校验 revision→迁移→临时文件 + fsync→原子替换”全过程；POSIX 使用 `LOCK_NB` 非阻塞轮询、Windows 使用 `LK_NBLCK`，超时参数必须为有限非负数（拒绝 `inf`/`nan`/负数/非数值），超时统一 `lock_timeout`，仅锁竞争错误重试、其他 OS 错误立即 `lock_failed`；过期 revision 返回 `revision_conflict` 且不覆盖；状态文件缺失/损坏 fail-closed，绝不自动初始化覆盖。
- CLI：
  ```bash
  aep coord-review-state init --state review_state.json --tag-prefix R19 --package-sha256 <64hex> --total-chunks 2
  aep coord-review-state sent --state review_state.json --index 1 --chunk-sha256 <64hex> --expected-revision 0
  aep coord-review-state ack --state review_state.json --index 1 --ack-text "收到 1/2" --expected-revision 1
  aep coord-review-state finalize --state review_state.json --verdict-file verdict.txt --required-marker "总体判断" --required-marker "结论" --expected-revision 2
  ```
  退出码：0 成功；1 业务拒绝/IO/状态无效；2 用法错误。

## 3. 内容寻址不可变 Anchor Pack（`coord-anchor-pack`）

- 模块：`agent_evolution_protocol.coordination.anchor_pack`
- Schema：`aep-anchor-pack-v1`、`aep-anchor-pack-manifest-v1`、`aep-anchor-pack-pointer-v1`
- 输入与来源声明：
  - `--prev-verdict-source-lane` 必填且必须等于 `--lane`；`--delta-source-lane` 与 `--artifact label=path[@lane]` 仅允许 `shared` 或本 Lane，禁止他方 Lane。
  - Manifest 逐输入记录 `kind, label, source_lane, origin, bytes, sha256, source_bytes, source_sha256, scan_profile, scanned_bytes, scan_passed`（`bytes/sha256` 为规范化文本身份，`source_*` 为原始输入身份；内存材料伪造任一字段即 `material_integrity_mismatch`），并如实写入 `forbidden_terms_scan_passed`、`cross_lane_isolation_proven: false`、`source_attestation: "caller-declared"` 与能力说明（词面扫描只是纵深防御，不是来源隔离证明）。
- 读取与大小硬门：每个输入有界读取 `read(max_input_bytes + 1)`（默认 2 MiB），超限拒绝；严格 UTF-8；LF 规范化；`--max-bytes`（默认 12000，范围 256..1048576）限制最终 pack 字节数，超限拒绝不截断。
- 两级词面扫描（扫描前 NFKC + 去零宽字符 + 空白折叠 + casefold）：
  - `strict`（头部/元数据 + `prev_verdict`）：显式 `--forbidden-term` + 自动他方 Lane 别名（`chatgpt` Lane 禁 `google/gemini/ai mode/ai模式/bard/deepmind/google ai`；`google` Lane 禁 `chatgpt/openai/gpt-4/gpt-5/gpt4/gpt5`）+ 他方会话指纹（如 `R19GG` 出现在 `chatgpt` Lane）+ 他方会话 URL。
  - `attribution`（`delta` + `artifact` 内容，避免误杀 “OpenAI-compatible API” 或 `openai.` 模块路径）：显式禁止词 + 他方归属短语正则（如 `chatgpt 认为`、`google 评审`、`gemini`、`google ai mode`）+ 他方会话指纹/URL。
  - 任一命中即退出码 1 并输出 `section/kind/term/offset`，不写输出文件、不静默删除或忽略；误报只能通过修订输入或显式调整参数解决。
- 不可变发布：输出 `<name>.<pack_sha256>.txt`、`<name>.<pack_sha256>.manifest.json`，校验摘要后最后原子更新 `<name>.latest.json` 指针；发布全程由专用 `<name>.publish.lock` OS 排他锁串行化，Windows/POSIX 均为有限非负数有界超时（`publish_lock_timeout`），仅锁竞争错误重试、其他 OS 错误立即 `publish_lock_failed`；指针携带 `revision`，**先做排序校验再做相同摘要幂等判定**（相同 pack 摘要不构成绕过）：数值 revision 更旧（`stale_publication`）或同 revision 不同摘要（`version_conflict`）拒绝覆盖，数值与非数值混用或非数值缺少合法 UTC `generated_at` 一律 `incomparable_revision` fail-closed；仅 pack 与 manifest 摘要都与现指针一致才视为 `exists_identical` 且不改写指针；指针与 manifest 的 `revision`/`generated_at` 在发布入口校验，损坏指针 fail-closed；旧版本永不覆盖或删除，指针更新失败时旧指针保持有效，不误报成功。默认不写时间戳（仅显式 `--generated-at` 时写入，且必须为真实 UTC ISO-8601），相同输入/参数下 pack 与 manifest 字节级一致且仅含 LF。
- CLI：
  ```bash
  aep coord-anchor-pack build --lane chatgpt --task-id T-1 --revision 1 \
    --prev-verdict prev.txt --prev-verdict-source-lane chatgpt \
    --delta delta.txt --delta-source-lane shared \
    --artifact diff=change.diff --forbidden-term "内部代号" \
    --out-dir packs --name anchor_pack
  ```

## 4. 不变边界

不修改 `tests/test_coord_live.py`；不改 `safety_gate`、账本 30s 锁/fsync 与 L3 锁粒度；不新增网络调用或第三方依赖；不开放生产自动派工、自动合码或自动发布；`native/` 仍不进核心 wheel；`aep-winprobe` 的 `schema` 保持 `aep-winprobe-v1`。
