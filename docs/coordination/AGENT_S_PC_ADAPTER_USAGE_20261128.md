# Agent S PcTools：AEP 固定指纹只读发现后端

状态：已实现并完成本机 **只读窗口枚举**验证；不是桌面投递器，不能代替
`正确原会话 → 输入 → 发送 → 可见 → ACK → 结果回读`。

本模块参考 [Agent-S](https://github.com/simular-ai/Agent-S) Windows 包中的
`PcTools/pc.ps1`，但 AEP 没有复制其运行时代码，也没有启动 `AgentS.Windows.exe`。
Agent-S 以 Apache-2.0 发布；AEP 的 pin、回执和验收逻辑为独立实现。

## 为什么必须使用 pin

原始 `pc.ps1` 路径加“调用者给的摘要”只能用于一次人工实验；任何调用者仍可以把
另一个脚本和其匹配摘要一起交给命令。常驻宿主不能接受这种动态执行来源。

`desktop_backend_pins/<pin-id>.json` 是 AEP 管理的不可覆盖记录，固定：

- Agent S 主程序 SHA-256；
- `PcTools/pc.ps1` SHA-256；
- 唯一允许动词 `apps`；
- bundle 绝对路径和 pin 自身摘要。

首次 pin 只会静态读文件并创建本地 JSON；不会启动 Agent S、改焦点、写输入、发送
消息或注册 MCP。以后若主程序或脚本摘要变化，probe 在创建进程前返回
`BACKEND_PIN_MISMATCH`。

## 本机已固定的包

2026-11-29 的只读验证固定了：

| 字段 | 值 |
| --- | --- |
| pin id | `agent-s-windows-local-20261129` |
| bundle | `E:\Downloads\Compressed\AgentS-Windows-x64` |
| `AgentS.Windows.exe` | `sha256:26a51acd7d204d5dd5c5e9b108af03992891697a08711bb9133778182c1a1221` |
| `PcTools/pc.ps1` | `sha256:7551e1a5f5b5ddedcad43611c358a7e1b1caccd7d54709e38f7920c749d78335` |
| 实际执行 | `apps`；已从 AEP 临时快照执行并删除快照 |

当时回执为 `APPS_OBSERVED`，且
`desktop_input_performed=false`、`message_visible=false`、`agent_ack=false`、
`task_result_readback=false`、`delivery_verified=false`。这是刻意的边界，不是缺失字段。

## 单行操作命令

从仓库根目录或任意目录执行均可。每条都是一条物理行，避免 PowerShell 粘贴续行错序。

创建新的本机 pin（不会运行桌面程序）：

```powershell
& 'K:\PythonProjects5\agent-evolution-protocol\.tools\agent-runtime\Scripts\python.exe' -m agent_evolution_protocol --coord-root 'K:\PythonProjects5\agent-evolution-protocol\coordination' coord-desktop agent-s-pin --agent-s-root 'E:\Downloads\Compressed\AgentS-Windows-x64' --pin-id 'agent-s-windows-local-20261129'
```

只读查看 pin 完整性：

```powershell
& 'K:\PythonProjects5\agent-evolution-protocol\.tools\agent-runtime\Scripts\python.exe' -m agent_evolution_protocol --coord-root 'K:\PythonProjects5\agent-evolution-protocol\coordination' coord-desktop agent-s-pin-status --pin-id 'agent-s-windows-local-20261129'
```

预览将要执行的只读操作（不创建进程）：

```powershell
& 'K:\PythonProjects5\agent-evolution-protocol\.tools\agent-runtime\Scripts\python.exe' -m agent_evolution_protocol --coord-root 'K:\PythonProjects5\agent-evolution-protocol\coordination' coord-desktop agent-s-pinned-probe --pin-id 'agent-s-windows-local-20261129' --timeout 20
```

明确执行一次窗口枚举：

```powershell
& 'K:\PythonProjects5\agent-evolution-protocol\.tools\agent-runtime\Scripts\python.exe' -m agent_evolution_protocol --coord-root 'K:\PythonProjects5\agent-evolution-protocol\coordination' coord-desktop agent-s-pinned-probe --pin-id 'agent-s-windows-local-20261129' --timeout 20 --apply
```

`--apply` 只被 `agent-s-probe` 和 `agent-s-pinned-probe` 接受；其他
`coord-desktop` 动作传它会被拒绝。执行时仅调用 PowerShell 7 `pwsh.exe`，只允许
`apps`。回执中 `argv` 表示已审计的来源计划；`executed_from_snapshot=true` 和
`executed_script_sha256` 才是实际临时快照执行的证据。

## 与常驻服务的关系

未来 `AEP-DesktopHost` 只能引用 pin id，不能从订单、聊天或任意环境变量中接受新的
`Agent S` 根目录、脚本路径、摘要或动词。它先把 `apps` 输出作为**候选窗口观察**，再由
严格会话证明、route calibration 和发送配方决定是否可继续。

当前 DesktopHost 仍是 observe-only 且未将此后端接入 dispatch；所以 pin 的存在不表示
DesktopHost 已恢复、也不表示任何 Agent 已被唤醒。

`DeepSeekRuntime/this-pc.patch.yml` 虽包含 `AGENT_S_PC_URL` 和
`AGENT_S_PC_AUTHORIZATION` 环境变量，但这只说明 Agent-S 可以在运行时消费一个 MCP
端点；它不证明本机存在固定、已认证或可供 AEP 使用的 MCP 服务。因此 AEP 不会自动写入
这些变量或注册该端点。

## 仍然成立的安全与验收边界

pin 防止无意的 bundle 漂移；它不是数字签名、Windows ACL、跨用户认证或恶意本地代码
防护。任何真正写入前仍必须满足 AEP 的严格发送配方、原会话租约和六段读回验收。

