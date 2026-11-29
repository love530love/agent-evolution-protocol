# AEP 常驻服务 + 托盘控制器说明

## 一、你要的形态：标准软件式托盘程序，不是黑窗体

启动后**没有控制台黑窗、不占任务栏**，只有一个专属图标缩在右下角系统托盘区。

**已按标准软件规范升级：**
- **专属图标**：`assets/aep-tray*.ico`，三节点环绕核心的 AEP 协作标识，三态配色
  （蓝=已安装 / 绿=Core 心跳新鲜 / 黄=Core 未验证或离线），16/32/48 三种尺寸，纯标准库生成、可校验。
- **中文菜单 + 标题**：`AEP 常驻控制 v1`，文案在 `scripts/aep-tray.strings.json`（UTF-8）。
- **气泡提示**：启动时弹"已缩到右下角托盘"。
- **单实例锁**：重复双击不会叠出多个图标和菜单。
- **定时刷新**：每 15 秒更新状态；左键双击看详情。

- **默认随安装启动**：`install-aep-service.cmd` 除了注册 `AEP-CoreHost`，还会为安装者注册 `AEP-Tray` 登录触发任务，并立即请求启动一次托盘。以后每次登录都会自动显示仪表盘。
- **正确判断托盘是否存活**：`AEP-Tray` 任务会运行 `wscript.exe` 启动隐藏托盘进程，因此任务随后显示 `Ready` 和 `Last Result=0` 是正常的，只代表启动器已返回。应检查 `coordination/runtime/aep-tray-startup.json` 的 `status=RUNNING`，或检查托盘单实例锁，不能只看计划任务状态。
- **手动启动/修复**：双击根目录 `start-aep-tray.vbs`（推荐，完全静默）或 `start-aep-tray.cmd`（可能闪一下）
- **升级后生效**：双击 `restart-aep-tray.cmd`（只重启托盘 UI，**不动后台服务**）
- **看状态**：左键双击托盘图标
- **右键菜单**：
  - `状态` — 仅显示 Core 协调面的任务/心跳状态；不把它当作 DesktopHost 或消息投递成功
  - `安装 / 启动服务（需管理员）` — 安装/启动常驻服务，弹一次 UAC
  - `停止 / 卸载服务（需管理员）` — **这就是"不需要时的关闭入口"**，弹一次 UAC
  - `打开安装回执` / `关于` / `退出托盘`

## 二、"不需要时在哪关" —— 三个入口任选

| 方式 | 操作 | 效果 |
|---|---|---|
| **托盘**（推荐） | 右键图标 → `Stop / Uninstall service (UAC)` → 点是 | 卸载常驻服务，托盘可留可退 |
| **命令行** | `Unregister-ScheduledTask -TaskName AEP-CoreHost -Confirm:$false`（管理员） | 卸载服务 |
| **任务计划程序** | 打开 `taskschd.msc` → 找到 `AEP-CoreHost` → 停止/删除 | 图形化管理 |

注意区分 **`Exit tray`（关托盘图标）** 和 **`Stop service`（关后台服务）**——前者只是收起控制界面，后者才是真正停掉常驻。

## 三、为什么之前 UAC 失败，现在修好了

报错 `#requires ... Windows PowerShell 7 ... does not match ... 5.1` 的根因：
`install-aep-service.cmd` 调用了 `powershell.exe`（系统自带的 5.1），而脚本头写的是 `#Requires -Version 7.0`。

修复：
- `.cmd` 改为先找 `pwsh.exe`（PowerShell 7），找不到再报错，不再用 5.1；
- bootstrap 提权时用**当前正在运行的 pwsh 路径**（`(Get-Process -Id $PID).Path`），
  不用 PATH 重新查找，避免提权后又解析回 5.1。

现在双击 `install-aep-service.cmd` 应正常弹 UAC。

## 四、装了什么（Core 常驻协调任务加登录后仪表盘）

- 任务名：`AEP-CoreHost`，身份 `SYSTEM`（`HighestAvailable`）
- 触发：**开机自启** BootTrigger，`ExecutionTimeLimit=PT0S` 无时限
- 自愈：失败后每 1 分钟重启，最多 3 次；单实例 `IgnoreNew`。这不是无限重启的
  Windows Service，也不是 WebSocket 常驻中继。
- 电池：插电/电池都运行（已改掉原来"电池就停"）
- 作用：纯协调控制平面，**不碰桌面**（桌面自动化仍由按需 DesktopHost 负责）
- 任务名：`AEP-Tray`，身份为安装者，触发为登录后启动，且仅在该用户的交互式会话运行。
- 作用：显示仪表盘和 Core 状态；它不是 Core 本身，也不发送桌面消息。退出托盘只关闭仪表盘；卸载会移除 Core 和托盘的自动启动任务。

## 五、怎么验证装成功

回执 `coordination/runtime/aep-service-install.receipt.json` 里 `status=TASK_REGISTERED`
只证明计划任务登记/启动请求成功，不证明 Core 已在运行，更不证明桌面消息已投递。

```
schtasks.exe /Query /TN AEP-CoreHost
```

再看身份绑定的心跳是否持续更新（tick 增长、pid 存活）：

```
pwsh -File .\scripts\aep-resident-status.ps1
```

`planes.core.status` 应为 `HEALTHY`。DesktopHost 和真正的原会话投递要单独验收：
`SESSION_LOCATED → INPUT_SUBMITTED → SEND_ACTION_EXECUTED → MESSAGE_VISIBLE → AGENT_ACK → TASK_RESULT_READBACK`。

## 六、安全边界

- 助手**没有**替你点 UAC、没有提权、没有在 SYSTEM 下执行任何东西——所有提权动作都在你双击后、
  由 Windows 弹窗经你确认才发生。
- 非提权直接跑安装/卸载脚本会 fail-closed：`exit 2`，不改动任何任务；安装器在
  已有回执时保留该回执，只有首次拒绝才写入 `NOT_ELEVATED` 诊断证据。
- K: 盘实测是本地固定盘（DriveType=3），SYSTEM 能访问仓库；若换成映射盘，安装脚本会主动拒绝。
- 托盘控制器只做状态读取 + 调用现成的安装/卸载脚本，不自己发明提权路径，也不发送桌面输入。
