# 本机能力盘点：哪些能当手脚，哪些只是"装在那儿"（v0.6.96）

> 回答的问题不是"有什么工具"，而是**"对同一份状态，本机上最强的读取手段是什么"**。
> 全部数据由 `aep do capabilities` 现场探出，不是抄文档。

---

## 1. 排序原则：按信息来源，不按功能多少

```
protocol   组件自己回答（它自己的 CLI / API）      ← 最强
file       文件、日志、trace、句柄记录了发生过什么
uia        窗口树描述了界面
ocr        只剩像素了                              ← 最弱
```

这个项目每一次自动化事故，都是在**错误的层**读状态：有协议时读像素、OS 进程才是事实时读心跳文件、
只有 argv 能证明归属时看进程名。所以矩阵按来源排序，而不是按"功能是否强大"。

`available` 和 `exercised` 是两件事：前者"装在机器上"，后者"跑过一次并回答了"。混为一谈会
要么写死一个能用的工具，要么信任一个会挂的工具。

## 2. 实测矩阵（2026-12-11，本机）

| tier | 能力 | available | exercised | 证据 | 耗时 |
|---|---|---|---|---|---|
| protocol | `powertoys` | ✅ | ❌ | `%LOCALAPPDATA%\PowerToys`，0.102.3101.0 | 95 ms |
| protocol | `powertoys-dsc` | ✅ | ❌ | `PowerToys.DSC.exe`，资源 `settings` / `profile` | 0 ms |
| protocol | `file-locksmith` | ✅ | ❌ | 存在，但**会挂**（见 §4） | 0 ms |
| protocol | `fancyzones` | ✅ | ❌ | `bin\PowerToys.FancyZones.CLI.exe` | 0 ms |
| protocol | `awake` | ✅ | ❌ | 存在，**没跑**（跑起来会改电源状态） | 0 ms |
| file | `etw` | ✅ | ❌ | `wpr.exe` + `logman.exe` | 0 ms |
| file | `schtasks` | ✅ | ❌ | `System32\schtasks.exe` | 0 ms |
| uia | `uia` | ✅ | ✅ | `a11y.check()` 实跑 | 1440 ms |

矩阵总耗时 **1.54 s**，其中 1.44 s 是 UIA 那一条。

## 3. PowerToys 到底给了什么

版本 **0.102.3101.0**，装的是带真 CLI 的那一版，不是只有 UI：

| 可执行 | 能干什么 | 对本项目的意义 |
|---|---|---|
| `PowerToys.DSC.exe` | `get/set/test/export/schema/manifest/modules`，资源 `settings`/`profile`，覆盖 **27 个模块**（含 PowerOCR、KeyboardManager、Awake、FancyZones、FileLocksmith、Workspaces） | **声明式读/写/校验设置**。`test` 天生是一个"状态对不对"的动词，和 AEP 的信封同构 |
| `bin\PowerToys.FancyZones.CLI.exe` | `get-monitors` / `get-active-layout` / `set-layout` / `get-hotkeys` | **显示器工作区与 DPI**，见 §5 |
| `PowerToys.Awake.exe` | `--time-limit` / `--pid` / `--expire-at` / `--use-parent-pid` | 无人值守时机器不能睡；`--pid` 让"唤醒期随执行器一起结束"成为内建属性 |
| `FileLocksmithCLI.exe` | `--json` / `--kill` / `--wait` | 理论上回答"谁占着这个文件"，实测见 §4 |
| `bin\PowerToys.AdvancedPaste.CLI.exe` | `transform`：plain-text / markdown / json | 文本整形，与执行链关系不大 |
| `PowerToys.WorkspacesLauncher.exe` | 启动已保存的工作区（应用集合 + 窗口布局） | 确定性启动，值得下一轮评估 |

## 4. 明确**不接**的，和为什么

**`file-locksmith` 会挂。** 这是本轮最有价值的负结论。从非交互进程 spawn 它，
`FileLocksmithCLI.exe --json <path>` 对临时文件、对 `notepad.exe`、**甚至对不存在的路径**都
6 秒不返回；而同一条命令敲进交互式 shell 会立刻返回 `{"processes":[]}`。
一个"只有人看着才回答"的能力，对本项目不是能力。所以探针停在"装着"，不接成动作。

顺带记一个坑：它对不存在的路径也返回 `{"processes":[]}` + 退出码 0。**空列表不能区分"没人占用"和
"文件不存在"**——任何接它的代码都必须先自己判路径存在，否则会把"文件没了"报成"文件空闲"。

**`powertoys-dsc` 只登记不接。** `--version` 实测 1.3–6.2 s，成本全在 .NET 启动。一条要 6 秒才说出
"装着呢"的诊断没人会跑。要用它的那天再付这个钱。

**`awake` 只登记不接。** 它是真手脚，但跑起来会改电源状态，而且会留下一个长命进程——本项目的孤儿问题
还没收完，不应该再添一个新的。接它需要先解决"这个长命进程归谁管、怎么续租、怎么收尸"。

## 5. 唯一接上的：`window-geometry`

```
$ aep do window-geometry
resolution [2560, 1440]   work_area [2560, 1392]   position [0, 0]
dpi 144                   scale 1.5
```

**为什么是它**：它消除一个具体的猜测。OCR 读回来的 `y` 坐标要和分带边界比大小，而 144 DPI 意味着
物理像素不是窗口报告的像素——`scale = dpi/96 = 1.5`。坐标换算搞错时，症状是"文字明明在那儿却判成不在"，
极难归因。

**为什么它敢接**：输出是**文本不是 JSON**，所以解析器是唯一的防线。它不填默认值：
字段缺失 → 该显示器 `complete: false` → 动作 `FAILED / UNPARSED_FIELD`；整段格式变了 →
`FAILED / UNPARSED_FORMAT`。**格式一变就报错，不返回 0**。

## 6. 系统自带那层（只登记，本轮不接）

| 能力 | 实测 | 为什么暂时不接 |
|---|---|---|
| `wpr.exe` / `logman.exe` | 都在 | ETW 能给出"进程启动+命令行+退出"的真实时间线，比轮询精确；但需要一次 trace 生命周期设计与文件清理 |
| `schtasks.exe` | 在 | 已在本项目使用；`/Query` 0.06 s vs `Get-ScheduledTask` 23 s 的教训已记录 |
| 剪贴板（`Set-Clipboard`/`Get-Clipboard`） | 读写都通 | 是真实的跨窗口通道，但写剪贴板是改共享状态，且没有廉价的原位探针；接它要先定"谁拥有剪贴板" |
| `quser` / `tscon` | 在 | 会话层信息；本轮用 `LogonUI` 是否在跑来判锁屏，够用 |
| `Win32_Process.Create`（WMI） | 可用 | 它能创建**不属于调用方作业对象**的进程——这正是本 Agent 起不了 `wsl.exe` 的原因。但它同时是一条绕过作业对象约束的通道，接它等于给自己开后门，**需要一次显式决定，不是顺手接** |

## 7. 明确没做的

- **没有加 OCR 探针。** 本机 WinRT 的 `Windows.Media.Ocr.OcrEngine` 从 pwsh 加载失败，我不确定是
  加载方式问题还是引擎缺失，所以不写进矩阵——`host_capabilities` 只登记**被验证过**的东西。
- **没有把 `capabilities` 做成"装了就能用"的清单。** `exercised: false` 的行明确标着"没跑过"，
  读者不会误以为验证过。
- **没有接 `--kill` 类动作。** PowerToys 的 FileLocksmith 有 `--kill`，本项目的 `process_census`
  也刻意没有 kill 动词。这个立场不变：杀别人的进程不可逆，留一个孤儿不是。
- **没有动 `awake`。** 见 §4。
