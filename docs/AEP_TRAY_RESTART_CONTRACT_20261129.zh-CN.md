# AEP 托盘安全重启契约（2026-11-29）

`restart-aep-tray.cmd` 不再使用 WMI、`Get-CimInstance`、模糊命令行匹配或强杀
`pwsh.exe`。这些方法会在 WMI 已挂死时放大卡顿，也可能误伤其它 MCP、Agent 或终端。

新的契约是：

1. 启动器只从自身仓库目录解析 `scripts\aep-tray.ps1`；
2. `pwsh.exe` 可由 `AEP_PWSH` 显式指定，否则解析机器安装、Preview 或当前用户的
   WindowsApps execution alias；不硬编码盘符；
3. 重启前仅探测 `Local\AEP-Tray-Controller-SingleInstance` mutex；
4. 若已有实例持有 mutex，命令返回 `SAFE_RESTART_REFUSED`，不杀任何进程。用户应在
   该实例的托盘菜单选择 `Exit tray`，再重新运行命令；
5. 若没有 owner，命令只请求运行本仓库的 `start-aep-tray.vbs`，输出
   `LAUNCH_REQUESTED`；它不是托盘已显示、Core 健康或桌面消息送达的证明。

这是一项“宁可明确等待人类确认，也不误杀或伪造重启成功”的防护。完整的无人工重启还需要
托盘进程本身实现带仓库/启动令牌的受控退出信号，并由新实例写入可核验的启动回执；该协议
尚未接入，因此不得把当前脚本描述为 Tailscale 式自愈服务。
