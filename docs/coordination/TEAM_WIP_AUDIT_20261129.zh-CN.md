# 2026-11-29 队友 WIP 审计：常驻面与桌面投递面

## 结论先行

本轮未提交改动里有多项针对真实故障的高质量修正，尤其是窗口/会话定位、
`busy` 误判、重复身份和收件箱投影；但它们仍是 **reviewed candidate**，不是
可宣称为“生产可用”或“已完成真人投递闭环”的能力。

本文件是只读审计记录，不转移任何源文件的 WIP 归属，也不授权批量暂存、合并
或发送消息。原始归属以 [WIP ownership ledger](../WIP_OWNERSHIP_LEDGER.zh-CN.md)
为准。

## 审计证据

在 `K:\PythonProjects5\agent-evolution-protocol` 使用项目解释器执行了不触碰桌面、
不注册任务、不发送消息的定向回归：

```powershell
& '.\.tools\agent-runtime\Scripts\python.exe' -m pytest -q `
  tests\test_uia3_driver.py `
  tests\test_handoff_worker.py `
  tests\test_relay_loop.py `
  tests\test_foundation.py `
  tests\test_window_identity.py `
  tests\test_desktop_acceptance.py `
  tests\test_send_action_recipe.py `
  tests\test_agent_s_pc.py
```

结果：`124 passed, 34 subtests passed in 3.19s`。

这只证明代码级回归未发现问题；它不证明任何厂商客户端的正确原会话、输入、
点击发送、消息可见、ACK 或结果回读。

## D 组：UIA / 协调候选改动

### 值得保留的部分

| 范围 | 已解决的问题 | 审计判断 |
| --- | --- | --- |
| `coordination/uia3.py` 的 `_activity` | 不再把历史消息中的“执行中”或隐藏的停止控件误判成当前客户端忙碌 | 针对 Qoder CN 假 BUSY 的修复合理，且有回归测试 |
| `wake_adapters/{uia_session,existing_window}.ps1` | 枚举进程的实际可见顶层窗，而不是依赖 Electron 可能为空的 `MainWindowHandle` 标题 | 有利于原会话窗口定位；仍需真实客户端矩阵验证 |
| `client_registry` / 窗口身份测试 | 精确标题匹配能避免 WorkBuddy 与 WorkBuddy AI 的前缀碰撞 | 正确的防串会话护栏 |
| `relay_drill.py` | 排除同一非空 `session_id` 冒充多个在线 Agent，并把发送者会话传入派工 | 对抗自循环/虚假在线计数有价值 |
| `handoff_worker.py` | 双收件箱投影去重、已有 presence 时拒绝会话不一致 ACK、写入 ACK 主体 | 对低能力 Agent 的收件箱可靠性有增益 |
| `foundation/io.py` | 原子写的异常包装与 UTF-8 解码失败处理 | 基础设施健壮性改进 |

### 尚未跨过的硬门

1. `uia3.py` 仍存在“找不到发送按钮或点击失败后改按 Enter”的隐式回退。
   这不满足严格发送配方，也不满足“点击按钮”和“明确回车”必须是不同可审计
   路由的要求。
2. `send_action_recipe.py` 尚未接入 `uia3`、`ui_fallback` 或 `commander_uia`。
   现在只能静态验证，不能阻止真实发送路径漂移。
3. 没有持久化 `SEND_ACTION_EXECUTED` receipt：缺少实际控件指纹、动作次数、
   发送前后 surface digest、消息摘要和事件/租约绑定。
4. 结果回读仍可由 relay 的 `reply_excerpt` 填充；它不是同一原会话的只读
   transcript/UIA 证据。
5. `handoff_worker.inbox()` 对已存在但损坏的 receipt JSON 缺少异常隔离；一个
   损坏文件可中断本次收件箱扫描。Agent 身份也仍是自报，不是强认证。

因此，D 组可作为后续严格发送链的候选基础，不能据此认定六阶段闭环完成。

## A 组：托盘 / 服务 / 部署候选改动

### 值得保留的部分

- 有明确的 CoreHost 与桌面执行面分层；托盘不直接伪装成消息发送器。
- 提供单实例 mutex、心跳刷新、UAC 明示入口、固定盘检查、安装回执和分层部署
  文档，方向正确。
- PowerShell 脚本静态解析没有语法错误。

### 当前阻断

1. 当前 PowerShell 7 环境没有 `Get-ScheduledTask`；`aep-tray.ps1` 和
   `install-aep-service.ps1` 直接依赖它，任务即使注册成功也可能显示失败。
   应使用 `schtasks.exe /Query` 的兼容回退，或调用既有 Python resident-status。
2. `deploy-once.ps1` 传入 `install-capability-runtime.ps1 -Install`，但后者未声明
   此参数；全新部署会发生参数绑定失败。部署文档复写了同一条无效命令。
3. `start-aep-tray.vbs` 硬编码 `C:\Program Files\PowerShell\7\pwsh.exe`；本机使用
   过 WindowsApps/Preview 路径，故“可移植”与实际启动路径不一致。
4. `restart-aep-tray.cmd` 使用 `Get-CimInstance Win32_Process` 并按宽泛模式强杀
   `pwsh`；本机已有 WMI 挂死和 MCP/控制台孤儿进程历史，这会放大卡顿和误杀风险。
   应改为自身 PID、创建时间、命令哈希受限的退出协议，并等待/核验结束。
5. 非提权安装会写 `NOT_ELEVATED` 回执，可能覆盖已有 `INSTALLED` 回执，和文档的
   “不覆盖”承诺冲突。
6. 安装/卸载没有证明进程树收敛、心跳新鲜或 SYSTEM 可访问的 `pwsh.exe`；仅有
   RestartCount=3 不是类似 Tailscale 的常驻监督。
7. 新托盘和服务脚本没有覆盖以上场景的自动化测试。

因此 A 组是很有前途的“人类可见协调面”原型，但当前保持 `HOLD`；它不能作为
稳定服务或真实桌面派工能力发布。

## 合入前的最小顺序

1. **先修 A 组可移植性**：参数一致性、`schtasks.exe` 回退、可解析并记录的
   `pwsh.exe` 路径、无 WMI/无宽泛杀进程的重启、安装后新心跳与任务结果验证。
2. **再接 D 组严格发送链**：配方 attestation → 独立发送动作 receipt → 同会话
   消息可见 → 同会话 ACK → 同会话结果回读。任何未知状态保持 `HOLD/UNCERTAIN`。
3. 每个厂商客户端独立做真人桌面验收；一个客户端的成功不可外推到其他客户端。
4. 等原持有者明确认领，或由用户明确转交后，以小范围提交、定向测试、全量回归
   的方式逐组入库；禁止 `git add -A` 式批量接管。
