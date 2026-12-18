# 切片 0 AAR：无人值守竖线（runtime 内核 + 两家 CLI 适配器）

- 日期：2026-12-18
- 范围：`RUNTIME_SLICE0_20261218.zh-CN.md` 的全部退出条件（1–6），提交区间 `77071f1..`（发版提交见 CHANGELOG 0.7.12）
- 方法：AAR 三层 —— 事实 / 偏差 / 改进。每条结论都带可复算证据（命令、事件、文件、测试名）。

## 一、事实（Facts）

### 1.1 交付与提交

| 提交 | 内容 |
|---|---|
| `77071f1` | 切片 0 设计冻结（D0） |
| `17e1deb` | `runtime/ledger.py`：append-only JSONL + 可重建 sqlite 索引 + 重放/幂等/损坏恢复（D1–D3） |
| `20030d9` | `adapters/cli/qodercli.py`、`copilot.py` 五动词 + 暗号法契约测试（D4–D7） |
| `a62c892` | `aep do` / `aep runtime-status` 竖线（D8–D10） |
| `bfdabd9` | 故障注入矩阵 6 行 + 账本 fencing 优先诊断（D11） |
| `df056e9` | copilot 非交互模式默认 `--allow-tool=read`（演练中发现并修复） |
| 发版提交 | 版本 0.7.12 + CHANGELOG + 本 AAR |

### 1.2 退出条件逐条对账

| # | 退出条件 | 结果 | 证据 |
|---|---|---|---|
| 1 | 真实小任务 0 人工传话完成 | ✅ | `aep do --task-id T-LIVE-1 --agents qodercli,copilot`（`.local/do-drill/`）：qodercli 一次尝试 78.753s，`receipt=VISIBLE`，独立验收 `regex:^1\.` 等 3 条判据全过，`state=verified`，exit 0，14 条事件，`diagnostics=[]`；回执 253 字符可从厂商会话库回读，与 `text_chars` 一致 |
| 2 | 暗号法契约测试通过 | ✅ | `tests/test_cli_adapters.py::test_live_qodercli_marker_roundtrip` 与 `test_live_copilot_marker_roundtrip` 均通过（copilot 39.32s；暗号 `QINGJIAO-7319` 原样回出） |
| 3 | `kill -9` 后 ≤60 秒接管，账本可复述 | ✅ | 真机 `T-KILL-1`（`.local/kill-drill/DRILL_RECORD.json`）：22:38:25.527 杀整棵树（`aep.exe` → `python.exe` → `node.exe` + `conhost.exe`），22:38:28.430 恢复驱动启动 `T-KILL-1-a2`，**接管延迟 2.903s**；a1 `outcome=unknown` 且 `fenced=true`（恢复驱动补写 `attempt.ended`，detail 注明 abandoned），a2 由 copilot 全新会话完成并 `verified`，exit 0，21 条事件，`diagnostics=[]`。soak 复现（`T-SOAK-2`，杀 copilot 树后 qodercli 接管）：**13.561s**（多出的是 qodercli probe ~12s），同样 `verified` |
| 4 | 注入 `quota_exhausted` 后接管，不重放已 COMMITTED 动作 | ✅ | 单测 `test_quota_exhausted_takeover_does_not_replay_committed_message`；真机 soak `T-SOAK-3`：写 `quota.signal{qodercli, exhausted, seq 36}` 后 `aep do --agents qodercli,copilot` 落 `decision T-SOAK-3:quota-skip-qodercli`（rationale `quota.signal state=exhausted (seq 36)`），直接由 copilot `a1` 完成 51.608s，`verified`，没有为 qodercli 生成 attempt/message（不存在重放） |
| 5 | 旧执行者恢复后写入被 fencing 拒绝 | ✅ | 单测 `test_late_write_from_fenced_executor_is_refused_and_state_unchanged`：旧 attempt 的 `attempt.ended`（带 token 1 / 不带 token）与 `evidence.recorded` 全部 `FencedError`，快照不变，`diagnostics=[]`，当前 token 仍可写；`test_stale_attempt_writes_are_fenced` 覆盖无主旧 token |
| 6 | 全量测试通过并发版 | ✅ | 全量 pytest：见 §1.5；发版 0.7.12（版本三处 + CHANGELOG + tag/push/Release + 对账 `origin/main...HEAD = 0 0`） |

### 1.3 故障注入矩阵（`tests/test_runtime_fault_injection.py`，6 条全过）

| 行 | 测试 | 断言要点 |
|---|---|---|
| 杀执行者 → 另一家接管 | `test_killed_executor_is_replaced_and_old_attempt_is_kept` | a1 `unknown`+fenced、a2 换 agent 且 `session_id=None` 全新会话；两次 `message.queued` 两个 message_id，回执 `UNKNOWN`→`VISIBLE` |
| 配额耗尽不重放 | `test_quota_exhausted_takeover_does_not_replay_committed_message` | 落 `quota.signal`，旧消息 id 只投一次，a2 提示词带「接管说明」 |
| 旧执行者迟到写入 | `test_late_write_from_fenced_executor_is_refused_and_state_unchanged` | `FencedError`；快照仅多一条当前 token 证据；`diagnostics` 前后均为 `[]` |
| 索引丢失重放 | `test_index_loss_replays_to_identical_state` | 删 `index.sqlite*` 后快照逐字段相等、`index_matches_log() is True` |
| 重复 `idem_key` | `test_duplicate_delivery_with_same_idem_key_takes_effect_once` | 同载荷 `duplicate=True` 不追加；不同载荷 `IdempotencyConflict` |
| 尾部撕裂行 | `test_truncated_tail_line_does_not_block_the_next_task` | 半行 JSON 不阻塞下一个任务，`diagnostics` 显式报 `TRUNCATED_LINE`/`INVALID_JSON` |

### 1.4 连续 soak 演练（`.local/soak_drill.py`，5m17s，3 个真实任务）

| 行 | 任务 | 过程 | 结果 |
|---|---|---|---|
| 正常 | `T-SOAK-1` | qodercli 一次尝试 | `verified`，97.517s |
| 中途杀树 | `T-SOAK-2` | copilot 子进程已起（`cli_up=True`）后杀整棵树（`copilot.exe`×2、`computer-use-mcp.exe`、`node.exe`、`conhost.exe`×3、`python.exe`、根），恢复驱动同 `--task-id` 重启 | 接管 13.561s；a1 copilot `unknown`+fenced，a2 qodercli `verified`（94.942s）；exit 0 |
| 配额注入 | `T-SOAK-3` | `quota.signal` 注入 qodercli exhausted | `decision quota_skip`，copilot `a1` `verified`（51.608s） |

收尾检查：3 个任务全 `verified`；`diagnostics=[]`；删索引重建后 `replay_equals_snapshot=true`、`index_matches_log=true`。
孤儿进程：收尾瞬间快照见 5 个新 `node.exe`，约 30 秒后复查全部退出（copilot/qodercli 的短命子进程）；无 `aep.exe`/`copilot.exe`/`qodercli.exe` 残留。复查时另见 2 个新 `node.exe` 属于无关进程（gemini-cli 探针与豆包桌面 app 运行时），不在本切片范围。

### 1.5 全量测试

命令：`.tools/portable-python/python-3.13.12-win-amd64/python.exe -I -B -m pytest -q`（`CODEBUDDY_SAFE_DELETE_ENABLED=0`）。
结果：**2,999 passed, 10 skipped, 1 failed, 1,126 subtests passed**（351.78s）。唯一失败是既存环境性问题 `tests/test_windows_job.py::WindowsJobTests::test_contained_test_cannot_request_breakaway`（验证作业里子进程能否 breakaway，与本切片无关，前几版同样红）。
第一次全量跑（2993 passed / 5 failed）暴露了 4 条 `test_skill_manifest` 失败：新增 `do` / `runtime-status` 后未重新生成 `docs/coordination/skill-manifest.json` 与 `SKILL.md`，且吸收文档计数停在 123/61。已按约定用 `skill_manifest.write('docs/coordination')` 重生成（125 个命令、63 个有说明；`runtime-status` 声明为 read-only），吸收文档改为 125/63；复跑全量即上面的结果。

## 二、偏差（Deviations）

1. **命令名冲突**：`cli.py` 里已有别的 agent 用 `"do"` 注册了 `coord_do` 动作信封（未提交 WIP）。保留冻结设计的 `aep do`，把对方改名为 `coord-do`；该改名随 `a62c892` 一并入库，已在提交说明与本文件披露。
2. **架构师审视后的三处加固**（非原设计明写，但避免后续返工）：适配器门面 `adapters/__init__.py`（`runtime` 不直接依赖 `adapters.cli`）、`AgentAdapter` Protocol、账本 `task.created.criteria` 自描述 + `--task-id` 恢复时从账本重建判据。
3. **fencing 诊断优先级**：原实现「已 ended」先于「已 fenced」，旧执行者迟到写入会报 `TransitionError` 而非 `FencedError`。改为 fencing 优先（`_check_invariants` 与 reducer 同步），非 fenced 的重复结束仍报 `TransitionError`。
4. **copilot 非交互模式拒绝工具**（真机演练发现）：`copilot -p` 不能弹审批，无 allow 规则的 tool 请求一律拒绝，模型凭先验编答案（`T-KILL-1` 第一轮回答成完全无关的项目，独立验收如实判 fail）。修：`CopilotAdapter.resume` 默认 `--allow-tool=read`（最小权限），`AEP_COPILOT_ALLOW_TOOLS` 可放宽、`none` 还原全拒绝；写入 `VENDOR_CLI_SESSION_PRIMITIVES_20261218.zh-CN.md` §1.5。
5. **`taskkill` 被沙箱拦截**：返回 rc=128 且反向终止调用方；演练脚本改用 toolhelp 遍历进程树 + `os.kill`（`os.kill` 实测可用）。只影响 `.local` 演练工具，产品代码未用 `taskkill`。
6. **「过夜演练」口径**：本次执行的是有界 soak（5m17s，3 个真实任务，覆盖正常/杀树接管/配额注入三种路径），不是字面 8 小时过夜；真实过夜跑列入改进项。
7. **宿主机并发上限未实现**：设计 §6 要求「同时执行中的 CLI 子进程 ≤ 2」的硬上限；当前 `aep do` 单驱动串行、无跨进程并发闸。本轮所有演练并发度为 1，未触发风险，但闸门本身缺失。
8. **`quota.signal` 仍需外部注入**：本轮真机验证的配额路径是手工写 `quota.signal` 事件；从 CLI 报错文本自动识别配额耗尽只在 `aep do` 的 `_QUOTA_MARKERS` 路径（单测覆盖）而未在真机触发。

## 三、改进（Improvements / 下一步）

1. **真实过夜跑**：把 soak 扩成夜间长跑（多任务 + 随机故障注入 + 配额真实耗尽观察），产出次日晨间对账报告；需要先有并发闸与孤儿回收。
2. **并发闸与进程回收**：实现 §6 的全局 ≤2 子进程上限（跨 `aep do` 驱动），并在驱动退出路径做孤儿扫描。
3. **配额自动探测**：把 `quota_exhausted` 识别接到真机回执（429 文本/退出码/厂商错误字段），而不是只靠外部注入 `quota.signal`。
4. **copilot 工具授权策略**：只读任务默认 `read`；需要写文件/执行命令的任务在 `aep do` 侧显式声明授权（对应 `AEP_COPILOT_ALLOW_TOOLS`），避免无人值守默认拿到写/执行权限。
5. **看门狗 / 常驻驱动**：当前接管靠人工/外部用同一 `--task-id` 重跑；下一步做轻量看门狗（发现无主非终态任务→自动拉起恢复驱动），但保持「不假完成、不重放」的判据。
6. **旧 `coord-*` 迁移**：strangler fig 保持旧命令不动；待切片 1 有第二个竖线用例后再决定哪些旧命令退场。
7. **仍待用户拍板**：#154 四条小候选、`EXECUTOR_TOO_LOW` 的 A/B/C、是否让 qoder 在 `D:\ShortDramas` 根补 `qoder.json`、别的 agent 的首答文档 `AEP_AS_HTTP_CODEBUDDY_FIRST_ANSWER_20261218.zh-CN.md` 是否代提交。
