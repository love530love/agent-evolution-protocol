# 运行时自足性：现状、缺口与已完成（2026-12-07）

> 目标（用户 2026-12-07 明确要求）：**项目应当自足**——把 Python 等运行时内嵌进仓库，
> 而不是拉起宿主机的解释器。理由三条，缺一不可：
> 1. 换一台新机器 clone 下来要能复现能力；
> 2. 不拉黑窗（一个没有内容的黑窗口体验很差）；
> 3. 不调用系统 Python，否则 `pip install` 会装到系统级解释器，而不是项目自己的环境。

本文只写**实测到的**事实和据此得出的结论，不写"应该大概可以"。
每一条都附可复算的命令。

## 0. 一句话结论（2026-12-07 更新）

自足运行时**已经建成并验证**：

```
$ .tools/portable-python/python-3.13.12-win-amd64/python.exe -I -B -m agent_evolution_protocol coord-runtime
"verdict": "SELF_SUFFICIENT"
```

- 解释器、base install、site-packages 全在仓库内（`inside_repo` 三项均真）；
- 带 `pythonw.exe`，看护链可无控制台启动；
- 第三方依赖（pywinauto / psutil / watchdog / mcp）装进运行时自己的 `Lib\site-packages`，
  **没有碰任何系统级解释器**；
- 剩下两处"仍在宿主解释器上"的地方需要一次人工 UAC（见 §4），不是代码问题。

## 1. 三个曾经同时坏掉的东西

### 1.1 能力运行时是从宿主解释器建的 venv

```
$ cat .tools/agent-runtime/pyvenv.cfg
home = D:\A
include-system-site-packages = false
version = 3.13.9
executable = D:\A\python.exe
command = D:\A\python.exe -m venv K:\...\.tools\agent-runtime
```

`include-system-site-packages = false` 说明**隔离是对的**（第 3 条在 venv 这一侧已满足：
pip 装进 venv，不进系统）。但 `home = D:\A` 说明**自足性不成立**：新机器上若没有 `D:\A`，
这个 `python.exe` 直接不可用。

`coord-runtime --process` 会把这件事直接报出来，不用人肉读 cfg：

```
"pyvenv_home": "D:\\A",
"verdict": "HOST_BASE_INTERPRETER",
"checks": { "base_install_inside_repo": { "code": "BASE_INSTALL_OUTSIDE_REPO" } }
```

### 1.2 便携运行时本来只有标准库

```
$ .tools/portable-python/python-3.13.12-win-amd64/python.exe -I -B -m agent_evolution_protocol --help
usage: __main__.py [-h] [--version] ... （113 个子命令全部可用）
```

即**协议内核本来就是零第三方依赖**，`src` 已在 `python313._pth` 里。
缺的只是 UIA 派工要用的 pywinauto 之类，见 §3。

### 1.3 embeddable 没有 venv / ensurepip / pip（这条是真的）

```
$ ...\python.exe -c "import venv"
venv MISSING ModuleNotFoundError
ensurepip MISSING ModuleNotFoundError
pip MISSING ModuleNotFoundError
```

所以 `install-capability-runtime.ps1 -Python <portable>` 会在建 venv 那一步失败。
这不是配置问题，是 embeddable 发行版的设计。

**但 `pythonw.exe` 是有的**——早期笔记里"embeddable 没有 pythonw"是错的，已更正：

```
$ ls .tools/portable-python/python-3.13.12-win-amd64/pythonw.exe
-rwxr-xr-x 104280 pythonw.exe
```

### 1.4 看护任务用的是宿主解释器，而且带控制台

用户截图里那个标题为 `D:\A\python.exe` 的空黑窗，就是 `AEP-DesktopHost` 任务拉起的控制台。
两个问题同时命中：宿主解释器（第 1、3 条）+ 黑窗（第 2 条）。

## 2. 自足运行时的结构

```
.tools/portable-python/python-3.13.12-win-amd64/
  python.exe / pythonw.exe         ← 便携解释器（含无控制台版本）
  python313.zip                    ← 标准库
  python313._pth                   ← 路径声明（embeddable 只认这个，PYTHONPATH 被忽略）
  aep-runtime.json                 ← 内核收据：逐文件 sha256，来源是 python.org 官方 embed 包
  Lib/site-packages/               ← 能力层（第三方依赖）
  aep-capabilities.json            ← 能力层收据：逐文件 sha256 + 声明的生成型缓存
```

`python313._pth` 现在是：

```
python313.zip
.
..\..\..\src
Lib\site-packages
import site
```

为什么必须有 `import site`：embeddable 默认**不导入 `site`**，于是 `Lib\site-packages`
里的 `.pth` 文件全部不生效——pywin32 正是靠 `.pth` 注册 `win32` / `Pythonwin`
并把 `pywin32_system32` 加进 DLL 搜索路径。不加这一行，`pywinauto` 会报
`ModuleNotFoundError: No module named 'win32api'`（实测过）。
`-I` 在每一处入口都在用，所以用户级 site-packages 进不来。

### 2.1 两层收据，各有各的严格度

| | 内核收据 `aep-runtime.json` | 能力层收据 `aep-capabilities.json` |
|---|---|---|
| 覆盖 | 运行时根目录的每个文件 | `Lib/site-packages` 下每个文件 |
| 来源锚点 | `archive_sha256`（python.org 官方包） | `requirements`（从 pyproject 解析） |
| 未登记内容 | 一律拒绝 | 一律拒绝，**除**声明的生成型缓存 |
| 生成型缓存 | 不适用 | `**/__pycache__/**`、`comtypes/gen/**` |

生成型缓存必须显式声明并排除，理由是实测的：comtypes 在**导入时**把 COM 包装器写进
`comtypes/gen/`，CPython 写 `__pycache__`。不排除的话，一个完全正确的运行时会在
**第一次被使用之后**立刻变成"校验失败"。这不是放宽标准——除这两类之外，
每一个字节仍然必须对得上。

## 3. 0.6.81 实际做了什么

1. **`aep coord-runtime`（新命令，只读）**
   把"自足/不自足"变成机器可判的结论，而不是靠人记得。
   两种模式：`--process` 看当前进程，默认看仓库里声明的那套运行时（CI 用这个）。
   `--strict` 时不自足就退出 1，可当 CI 红灯。
2. **`scripts/install-portable-capabilities.ps1`（新）**
   把 `pyproject.toml` 的 extras 解析成需求串，用 `--target` 装进便携运行时自己的
   `Lib\site-packages`。pip 从已有 venv **借来**运行（`sys.path` 临时插入，不复制、不安装到宿主）。
   装完先**导入验证**再写收据，最后整体复验。
3. **`scripts/runtime-common.ps1`**
   拆出 `Test-AepRuntimeCore`；`Test-AepRuntime` 支持已声明的能力层；
   新增 `Test-AepCapabilityLayer` / `Update-AepRuntimeReceipt`。
   未登记内容仍然拒绝（`extra.dll` 这类测试照旧通过）。
4. **`aep.ps1 --runtime-doctor`**
   输出增加 `capability_layer` 与 `headless_launcher` 两项。
5. **`scripts/register-supervisor-task.ps1`**
   运行时解析顺序改为「便携运行时 → venv」，并把仓库内的 `python.exe` 自动换成同目录
   `pythonw.exe`；仓库外的 base 解释器不动（改它会静默改变任务信任的运行时）。
6. **`scripts/aep-desktop-guardian-runner.py`**
   site-packages 不再硬编码 `agent-runtime`，改为按优先级逐个 `site.addsitedir`；
   日志行记录 `interpreter=` 与 `prefix=`，下次退出至少知道是谁退的。
7. **`scripts/register-elevated-desktop-order-task.ps1`**
   `Resolve-ApprovedAepPython` 白名单加入便携运行时，**且只在其能力层存在时**才排第一位
   （没有 pywinauto 的运行时不能抢占有 pywinauto 的那个）。
8. **`scripts/elevated-maintenance.ps1`（新，入库）**
   替换此前散落在 `.local/` 的一次性脚本。看护任务迁移只换可执行文件、
   **原样保留参数**（改参数会静默改变 coordination root 或 interval），
   迁移后重启并验证 `/health`，失败自动回滚。

## 4. 仍需一次人工 UAC 的两处

这两处**不是代码问题**，是 Windows 的权限边界：

- `AEP-DesktopHost` 任务当前仍指向 `D:\A\python.exe`。改任务动作需要管理员：
  `schtasks /Change /TR` 有 261 字符上限，`Set-ScheduledTask -Action` 普通令牌返回拒绝访问。
- qoder 派工需要执行器以不低于目标的完整性级别运行（UIPI 单向）。

入口已就绪：桌面 `AEP-提权投递qoder.vbs`（纯 ASCII，`ShellExecute` + `runas` + windowstyle 0，
无控制台）→ `scripts/elevated-maintenance.ps1`。非提权时明确 `REFUSED` 并退出 2（已实测）。

## 4.1 副作用：`-I` 和 `-S` 在这台运行时上都观测不到（0.6.87 修）

这是 0.6.81 加 `import site` 换来的代价，必须写下来，否则每个新闸门都会重犯：

| 你写的判据 | 实测结果 | 为什么 |
|---|---|---|
| `sys.flags.isolated`（期望只有 `-I` 才为 1） | **恒为 1** | 存在 `._pth` 时 getpath 自己就设了 isolated |
| `sys.flags.no_site`（期望 `-S` 时为 1） | **恒为 0** | `._pth` 的 `import site` 在 site 之后又把它启回来 |
| `-I -S` 下 `sys.path` 不含工作区 | **假**，里面有 `<repo>/src` | `._pth` 写了 `..\..\..\src` |

后果：`validation_worker.py` / `external_job_worker.py` 的 `-I -S` 闸门**永远打不开**，
`coord-improvement validate` 在本运行时完全跑不起来（20 个失败的直接原因）。

修法不是删判断，而是**换成能观测的事实**：把 `sys.path` 里解释器安装目录之外的项全部清掉，
核验无残留，且 `sitecustomize`/`usercustomize` 未被执行过（已执行就无法撤销，只能拒绝）。
两处引导各自持有一份（守卫必须在任何工作区模块可导入之前运行，所以它不能住在工作区模块里），
由 `tests/test_bootstrap_isolation.py` 锁住两份一致。

**由此得到的通用规则：在这台运行时上，任何基于 `sys.flags` 的闸门都等于没写。**
要守的性质必须直接检查（路径、已导入模块、文件哈希），不能检查标志位。

## 4.2 收据排除规则只能有一份实现（0.6.87 修）

`**/__pycache__/**` **匹配不到顶层的** `__pycache__/`——PowerShell 的 `-like` 把 `**` 当两个普通 `*`，
于是 `**/` 需要一个真实存在的 `/`。实测症状：导入 pythoncom 会在层根写下
`__pycache__/pythoncom.cpython-313.pyc`，层立刻被判为"有未登记文件"。

更糟的是**写入端和校验端各自实现了一份**：校验端学会了剥掉前导 `**/`，写入端没学，
于是刚装好的层自己校验自己就失败（`Capability receipt lists files that are not on disk`）。
现在两端都调 `Test-AepGeneratedPath`。**一条排除规则只允许有一个实现。**

## 4.3 运行时必须能跑自己声明的测试套件

`pyproject.toml` 声明 pytest 是运行器，但能力层里没有 pytest ⇒ 51 个测试模块在
`unittest discover` 下直接导入失败，看起来像"项目烂了"，实际是运行时缺件。
已用 `scripts/install-portable-capabilities.ps1 -Extras windows,desktop,events,test -Install -Force`
把 `test` extra 装进运行时（pytest 9.2.0 / jsonschema 4.26.0，2395 文件，四个导入探针全过）。
全量结果：**2500 passed / 1 failed / 6 skipped / 1121 subtests passed**。

## 5. Rust 侧

本仓库目前没有需要内嵌的 Rust 产物。`github_copilot` 的客户端是 Tauri(Rust) 应用，
属**外部依赖**，不应内嵌进本仓库。它起不来的原因是环境侧，见 §6。

## 6. 附：github_copilot 真正起不来的原因

用户提供的截图给出决定性证据：

```
Failed to setup app: runtime error: failed to create webview: WebView2 error:
WindowsError(Error { code: HRESULT(0x80080005), message: "服务器运行失败" })
```

`0x80080005 = CO_E_SERVER_EXEC_FAILURE`：**WebView2 运行时无法被创建**。
所以此前"四种启动方式都无窗口"不是启动方式的问题，而是该 Tauri 应用在创建 webview 时就崩了。
这解释了 `session list` 为什么一直回 `GitHub Copilot isn't running`。

修复方向（环境侧，不是本仓库代码）：修复/重装 WebView2 Evergreen Runtime，
或确认 WebView2 用户数据目录权限。修好后 `github session list/status/send` 即可用——
那是比 UIA 打字可靠得多的原生通道。
