# 多 Agent 协作与接力审计（Codex，2026-11-22）

## 本次证据和边界

- 工作区 `K:\PythonProjects5\agent-evolution-protocol`；检查时 HEAD `78b0eaf`。工作树有大量他人未提交改动；本审计不将它们视作已发布，也不覆盖它们。
- 早前 Qoder 单次派工事件 `20261122T034130140395Z-bef2fe82` 的回执为 `message-visible`，`agent_accepted=false`；`docs/coordination/QODER_FAIL_CLOSED_REVIEW_20261122.md` 出现匹配挑战串和实际审查结果，属于工件侧佐证。原会话 ACK 的机器回执仍须独立核验与归并。
- `docs/coordination/OVERNIGHT_20261122.zh-CN.md` 记录两个真实参与者的 relay drill 2/2 VERIFIED；这不能直接证明所有客户端原会话自动唤醒或跨天无人值守。
- 全队通报 `20261122T104739054291Z-fe4354b437f1`；最新 CI 更正 `20261122T104822144305Z-0991e7be9c62`。这证明协作日志落盘，不证明各客户端已读。

## P0：远程 CI 缺失依赖

GitHub Actions run `45004928577` 对 `78b0eaf` 的 Ubuntu/Windows、Python 3.10/3.12 四个矩阵均失败。日志显示 `test_relay_duty` 与 `test_relay_resources` 无法导入 `federation.command_handoff`，`test_succession_board` 无法导入 `coordination.collab_health`。这两个文件在本机存在但在检查时尚未被 Git 跟踪；本机测试结果因此不能代表干净 checkout 可运行。

行动：由相关作者核对完整依赖闭包和文件归属后按组提交；在干净 checkout 跑测试并核实最新 GitHub Actions。已向全队及 `workbuddy` 信箱请求协作，尚未证实对方已读或接单。不要把 11 月 16 日旧 run 的 manifest 问题误认为最新失败原因。

## P1：额度中断后的接力

本机未跟踪的 `docs/HANDOFF_UNDER_QUOTA.zh-CN.md` 描述了角色接管状态机与能力契约，但两套能力词表尚无自动映射，CLI 描述为只读，生产级自动唤醒和跨厂商接力尚需实机证据。内置子任务也曾在本次工作中遇到 usage limit，说明提前保存检查点和可由其他执行者读取的进度很重要；不能假设总能预知额度或来得及写最后一份交接。

建议以持久工作区保存需求、角色状态、未完成操作、证据和接替所需最小上下文；由实际执行者上报配额状态，未知状态保持未知。优先验证一次真实执行者中断 → 接替者读快照 → 继续工作 → 产物验收，明确去重和在途外部操作结果。

## P1：唤醒、会话定位和回执

`docs/REAL_DISPATCH_CARDPOINTS_20261122.zh-CN.md` 记录 Qoder 和 WorkBuddy 的真实可见消息、后台 OCR 限制和会话租约处理；其中有模型接单动作及客户端报错，但不能统一提升为完成。按目标区分进程/窗口、工作区、原会话、输入、消息可见、同事件 ACK、结果回读和工件核验。租约不确定时先核对，不重复发送。

不同 `qoder` / `qoder_cn`、`workbuddy` / `workbuddyai` 身份不能用相似窗口名替代；代理和专家 presence 不能视为对应厂商客户端在线。忙碌时能否插话应按具体客户端版本现场验证，无法证明则排队或回报，而不停止正在执行的任务。

## P2：本机模型

`.models/Qwen3-0.6B/model.safetensors` 存在，大小 1,503,300,328 字节；`scripts/model-status.ps1` 报 `model_complete=True`、`cuda_driver_detected=True`。这只证明所列文件及驱动检测通过，不证明 CUDA 推理、决策质量、接管或派工成功。应单独记录运行时、显存、耗时与任务成功率。

## 下一轮验收

1. 完整依赖入库并通过最新远程 CI；保存提交 SHA 与运行链接。
2. 至少两个不同厂商真实原会话完成定向任务，并分别保留同事件投递、ACK、结果和工件证据。
3. 做一次配额/进程故障注入接力，检查在途任务幂等、持久恢复及用户最新指令优先级。
4. 对进程启动与回收验证所有权、父子关系和存活状态；不因命令行相同就终止其他会话。

## 11-22 晚：两条延迟派工复盘和隔离修复

- Qoder 订单 `2026-11-22T1051040512740000-d2678f28` 在输入前发生 `SESSION_FINGERPRINT_MISMATCH`：已存指纹的会话标记是“请加入项目协作区”，现有 profile 却使用工作区名 `agent-evolution-protocol`。这是配置不一致，不能作为现场会话证明；现场 Qoder 则打开了 FlagGems 工作区。
- Qoder CN 订单 `2026-11-22T1051263215130000-ec3baa64` 也未输入。目标完整性级别未知；只读测量 `OpenProcess` 成功，`OpenProcessToken` 返回错误 5。未知不能被描述为已证明 UIPI 阻止输入。
- 忙转闲恢复：隔离测试复现历史含 `INPUT_SUBMITTED` 时，订单先被错误标为 `DEPOSITED` 并列入 `dispatched`，但底层重试守卫阻止 UI 输入。应修状态误报，不应声称已经发生重复发送。
- 现有 `AEP-DesktopHost` 已启动并于 10:56:23Z 输出 `observe-only` 新心跳；它不自动派发。机器托盘控制器进程存在；托盘图标或宿主心跳均不代表原会话接单。
- 独立工作树 `C:\Users\love\AppData\Local\Temp\aep-deferred-fix-43e8db986e854411ba6da7d3ec5bbbd8` 的整合 HEAD 为 `7aaf139437ebe88f4acea0851c09dda578610fda`，含状态迁移、权限未知分类、严格选择器与两级导航原型；联合回归 210 passed、2 skipped、5 subtests。基底 `78b0eaf`；尚未合入共享主树或推送，需和持有 UIA/coordination 未提交修改的队友逐块整合。
- 仍欠：工作区→原会话两级切换、活动会话独立核验、同一事件合法恢复、消息可见与 ACK/结果读回；上面的隔离测试不是实机闭环。
- 两级导航隔离原型 `4711a20`（前置 `d931583`），工作树 `C:\Users\love\AppData\Local\Temp\aep-uia-selector-5b7dd5235f95410da06e4521da2ee513`，离线模拟 61 passed、3 subtests；尚未接入派工器或 CLI，亦未在真实客户端校准。
- `AEP-DesktopHost` 18:56 启动后在 18:58 左右退出，最后心跳 tick=3；状态重新变为 Ready，退出码 `0xC000013A`，实际触发源未知。旧任务 XML 为 `PT23H` 且无失败重启；托盘进程独立存在。隔离注册器原型 `cb4b470` 尝试 hidden、有限失败重启及注册后 XML 校验；仅模拟 4 passed，尚未实机部署，固定 PowerShell 路径也需为可移植性完善，与主树注册器 WIP 需协调合并。
