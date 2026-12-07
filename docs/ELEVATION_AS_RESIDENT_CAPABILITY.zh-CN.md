# 提权不是每次派工的前提，而是常驻能力（P0 修复，2026-12-07）

> 用户判断（2026-12-07，采纳为 P0）：**"没提权就不能运行，这很荒谬……不然长程任务无人值守必然会停滞"**。
> 这个判断是对的，而且比"再加一层脚本"更根本。

## 1. 问题不是"提权很难"，是"提权被放在了错误的位置"

之前的设计里，提权是**每一次派工**的前置条件：

```
派工 → 需要最高完整性 → 注册单订单任务 → 人工 UAC → 执行 → 任务消失
```

下一次派工，再来一遍。无人值守的夜里没有人点，所以队列就停在那里。

但需求从来不是"每一次都要一个 UAC"，需求是：

> **执行器的完整性级别必须不低于目标。**

这是一条**关于进程**的约束，不是关于**事件**的约束。把它实现成"每次事件都要人批"，是把常驻能力错做成了一次性仪式。

## 2. 为什么 qoder 需要提权

UIPI（User Interface Privilege Isolation）是**单向**的：低完整性进程不能向高完整性窗口发送输入。
实测：

```
coord-a11y check --pid 47040
  target_elevation  : unknown      ← 读不到 token = 目标更高，不是探测失败
  executor_elevation: standard
  drivable          : false
  blocked_by        : TARGET_NEEDS_ELEVATION

coord-process-probe --pid 47040
  name: Qoder.exe   ONLINE   510 MB   ← 是真的主进程，不是影子窗口
```

所以 qoder 主进程跑在更高完整性级别上（`Path` 读不到、token 读不到，两者同源）。
只要它这样跑，任何自动化都必须 ≥ 它。

## 3. 三条路线，以及为什么选第二条

| 路线 | 做法 | 代价 | 结论 |
|---|---|---|---|
| A. 让 qoder 降权 | 以普通用户身份启动 qoder | 需要改用户习惯；若 qoder 自我提权则无效 | **值得做，但不能作为唯一依赖** |
| B. **常驻提权执行器** | 一个 `RunLevel Highest + LogonType Interactive` 的计划任务，常驻消费订单账本 | 一次性 UAC（安装时） | **采用**：与"谁提权的 qoder"无关，且无人值守真正成立 |
| C. UIAccess 签名程序 | 装进 Program Files 并 Authenticode 签名，声明 `uiAccess="true"` | 需要代码签名证书 + 安装器 | 记作未来选项，当前不划算 |

**为什么不用 Windows 服务**：UI Automation 只能驱动**交互会话**里的窗口。服务在 session 0，
看得见自己、看不见桌面 —— 会得到一个"已提权但什么都点不到"的东西。
`RunLevel Highest + LogonType Interactive` 是唯一同时满足「完整令牌」和「用户桌面」的组合。

## 4. 实现

### 4.1 常驻执行器 `scripts/aep-elevated-executor.py`

- 启动即校验自身是否提权；**不提权就 `REFUSED` 退出 2**。
  一个不提权的"执行器"会在任务列表里显得健康、然后静默失败每一次派工——比不跑更糟。
- 每 tick：读 `coordination/elevated_targets.json` → 扫 `commander/inbox/*.json` →
  挑**最多一张**合格订单 → 调用与单订单完全相同的
  `scripts/run-elevated-desktop-order.ps1 -Apply`（**同一条已审计的路径、同一种回执**）。
- 一个 tick 只发一张：一串订单同时涌来会变成一串窗口互相抢前台。
- 日志 `coordination/runtime/aep-elevated-executor.log`，5MB 轮转，append-only。

### 4.2 能力围栏（常驻提权循环必须有）

| 围栏 | 规则 |
|---|---|
| 目标白名单 | 只碰 `elevated_targets.json` 里声明的目标；**文件缺失 = 谁都不碰**（fail closed，不是 fail open） |
| 白名单位置 | `coordination/` 被 gitignore，所以**随仓库发的是 `runtime/elevated_targets.json`**；`<coord_root>/elevated_targets.json` 是本地覆盖，优先级更高。否则新 clone 会得到一个"永远正确地什么都不做"的执行器 |
| 不创建订单 | 只消费人/协调器已经 `DEPOSITED` 的订单，自己永不产生订单 |
| 不启动客户端 | `allow_launch: true` 的订单一律跳过（启动客户端是更大的能力） |
| 过期不发 | `expires_at` 已过的跳过 |
| 一单一回执 | 已有回执的跳过（worker 也拒绝覆盖） |
| 解释器白名单 | 只跑仓库内 `pythonw.exe`（便携运行时优先），不拉宿主解释器 |

### 4.3 注册 `scripts/register-elevated-executor-task.ps1`

```
AEP-Elevated-Executor
  exec       : .tools\portable-python\<ver>\pythonw.exe      ← 无控制台
  args       : -I -B scripts\aep-elevated-executor.py --coord-root ... --interval-seconds 30
  RunLevel   : Highest
  LogonType  : Interactive
  Trigger    : AtLogOn
  Settings   : MultipleInstances=IgnoreNew, ExecutionTimeLimit=PT0S, RestartCount=3
```

`ExecutionTimeLimit=PT0S`：2026-12-06 那次就是被"有上限的执行时间"切断的，不能再犯。
`RestartCount=3` 覆盖崩溃，不需要人。

### 4.4 一次点击装完

`scripts/elevated-maintenance.ps1` 现在是三步，同一次 UAC 全部完成：

1. 提交一张订单并跑**探针**（只读，不往对端写一个字）
2. 把看护任务迁到仓库自带的 `pythonw.exe`
3. **安装并启动常驻提权执行器** ← 从此不再需要点击

## 5. 验收标准（尚未达成，逐条打勾）

- [x] 执行器非提权时 `REFUSED` 退出 2（实测）
- [x] 白名单缺失 → `NO_DECLARED_TARGETS`，不发任何东西（实测 + 单测）
- [x] 过期 / 非 DEPOSITED / `allow_launch` / 已有回执 一律跳过（6 个单测）
- [x] 一个 tick 只发一张（单测）
- [ ] `AEP-Elevated-Executor` 任务真的注册成功（需要一次 UAC）
- [ ] 无人值守场景：放一张订单进去，不点任何东西，回执自己出现（需要任务已装）
- [ ] qoder 探针在最高完整性下报 `drivable=True`

最后三条必须在真机上完成才算闭环；在那之前，本文不声称"无人值守已解决"。
