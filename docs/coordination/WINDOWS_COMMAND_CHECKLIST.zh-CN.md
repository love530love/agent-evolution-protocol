# 本机 Windows 命令前置检查表 v1（2026-12-15）

> 用途：**派工单开头贴 §0 + §1，执行前先读 §2，任何"清理进程"动作前先读 §3。**
> 触发原因：2026-12-15 一轮里，同一条 `reg query` 的旗标被 MSYS 改写，导致我把「命令语法坏了」
> 读成「注册表值不存在」，并进而公开发布了一条**错误结论**（"TdrDelay 已在 12-05 被清空，防护是关着的"）。
> 同轮另有两次假读数（`Get-Process.ParentProcessId` 造成"100% 孤儿"、一次管道吞掉退出码）。
> 这张表只收**已在本机实测**的条目；未自验的写在 §5 并标「转述未复核」。

## §0 一条根因，修掉一整类错误

git-bash（MSYS2）会把看起来像路径的单斜杠参数改写成 Windows 路径。

```bash
export MSYS2_ARG_CONV_EXCL='*'      # ← 放在任何调用 sc.exe/schtasks.exe/reg.exe/tasklist.exe 的命令之前
```

- 实测：加此行后 `reg query 'HKLM\SYSTEM\CurrentControlSet\Control\GraphicsDrivers' /v TdrDelay`
  → **rc=0**，返回 `TdrDelay REG_DWORD 0x3c`。
- 不加：同一条命令 → `ERROR: Invalid syntax.`（**注意：退出码仍可能是 0，见 §4**）。
- 备选（单条命令级）：所有旗标双写斜杠 `//v`、`//FI`、`//FO`、`//NH`。已实测可用。
  两种修法都实测过；**`MSYS2_ARG_CONV_EXCL` 优先**，因为它覆盖整条命令，不依赖我记得逐个旗标改形。

## §1 先查有没有现成的尺，再动手（本轮最大浪费项）

本机 12-12 起已有一套无 WMI 的进程尺，**12-15 本轮我在没读它的前提下手搓 pwsh/CIM/tasklist，撞墙 4 次**。

| 任务 | 用这个 | 不要用 | 它造成的假读数 |
|---|---|---|---|
| 进程树+命令行 | `python C:\Users\love\diag-cmdline.py` | `Get-CimInstance Win32_Process` | 前台 >120 s 无输出 → 被我误判"CIM 不可用" |
| 谁是孤儿（只报告） | `python C:\Users\love\kill-orphans.py` | `Get-Process \| % ParentProcessId` | **该属性不存在** → 列全空 → 我读出"100% 孤儿" |
| 端口归属 | `netstat -ano \| grep -i LISTENING` | `Get-NetTCPConnection` | 600 s 超时、零字节、stop 失败 |
| 服务清单 | `sc.exe query type= service state= all` | — | 加 §0 后实测 379 条 / rc=0 / <40 s |
| 计划任务 | `schtasks.exe /query /tn X /xml` | `Get-ScheduledTask` | 本轮无输出（**未定性**，不得据此判"无任务"） |
| ComfyUI 守护白名单 | `C:\Users\love\comfy-guard.conf`（现值 8 pid） | 自己拼 pid 列表 | 单一事实源被绕开后，各脚本判据漂移 |

`kill-orphans.py` 的文件头注释已经把 12-12 的**连带死律**写进代码：
"Without it this branch reaps the .venv launcher trampoline the moment its bat host cmd is gone,
and the worker listening on 8888 dies as collateral in the next round."
⇒ 动进程之前先读这个注释，不要重新推导。

## §2 读数三条硬规矩

1. **某列全空 = 仪器坏了，不是数据为空。** 先证明这一列取得到值，再用它做判断。
2. **退出码禁止过管道。** `cmd | head -10; echo $?` 量到的是 `head`。
   要量第一条命令用 `${PIPESTATUS[0]}`（本轮实测：`sc.exe query … | grep -c …` → 计数 379、`rc=0`）。
3. **报错文本 ≠ 阴性读数。** `ERROR: Invalid syntax.` / 空输出 / 超时，三者都只说明**这条尺没工作**，
   不能读成"值不存在/进程不存在/服务不存在"。
4. **`Get-NetTCPConnection` 在本机既会假空又会挂死，端口归属一律用 `netstat -ano -p tcp`。**
   12-15 09:41 一个逐端口循环（8188,8886,8888,8889,8890,64462,8793）里它先对
   **8188 / 8886 / 8888 全部返回 0 行**，脚本的 `else` 分支据此打出「no listener」——
   而 90 秒后 `netstat -ano -p tcp` 一秒返回，实测 `8888←94904`、`8188←101332` **都在听**，
   与 §4 的固定读数同 pid ⇒ socket 自始存在，不是时间差。随后该循环**再未返回**，600 s 超时被杀。
   危害在于它**不像坏了**：假空 + 自建 else = 一条语法正常、语义错误的读数。
   CIM 仓库在忙时（本机常年多 agent 并发）两类失败会同时出现且都静默。
5. **带连字符的标识符禁止大小写不敏感检索。** 12-15 查 `grep -i "MEMORY-"` 命中 107 次，
   逐条核对**全是 `memory-remote-config`**，真目标 `MEMORY-<字母>` 实为 **0 次**。
   假阳性比假阴性更贵——它会让你宣布一个不存在的证据。先定大小写，再定命中数。

## §3 进程收束三条禁令（本轮新证，最重要）

`kill-orphans.py` 的孤儿名单**不可直接执行** `-Kill`。12-15 09:04 实测 14 条候选里：

- `grep.exe pid=105564`：**CPU 累计 320.3 s / 墙钟 326 s ≈ 98% 占用** —— 它正在跑，是某个 agent 回合的活体工具调用；
- `head.exe -30 pid=19752`、`tail.exe -30 pid=96136` —— **就是写下这几行的那次命令自己的下游管道**；
- `node.exe pid=26272`（born 08:16，ws 65.8 MB）—— AI-Browser-Bridge 常驻服务，其启动树的根按设计早已消失；
- 4 个 `bash.exe -c "{ source …/shell-snapshots/… }"` —— Qoder 自己的 shell 快照宿主。

**"父进程已消失"在本机有三类互斥成因**：① 真残留；② 活体工具调用（其包装壳先退，子进程继续干活）；
③ 设计上根就没了的常驻服务。三者 ppid 判据完全同形。

- ❌ **反证一条我试错的判据**：「连续 N 次采样仍在 ⇒ 是残留」。**错**。活体调用的寿命由**自身工作量**决定
  （实测 5.4 分钟），不由父进程决定。用持久性筛，正好把最不该杀的留下。
- ✅ **可用判据（本轮确立，尚未固化为工具）**：对同一 pid 取**两次 CPU 时间增量**。
  增量 > 0 ⇒ 在干活，禁杀；增量为 0 且年龄大 ⇒ 才进残留候选。取数：
  `Get-Process -Id …` 的 `.CPU` 字段（这个字段可信；**只有 `ParentProcessId` 不存在**）。
- 一律先 `report-only`，点名按 pid 逐个来，**不整树**；要整树时**先 cmd 后 conhost**，
  颠倒会让 conhost 变孤儿、下一轮把 bash/python 一起吸进点名集（12-12 的连带死法）。
- 验证只看**端口归属是否易主**，不看 `Get-Process -Id`（拆除瞬间假性返回空）。
- F52：SIGABRT 后的 GPU 进程用户态杀不掉（`taskkill /T /F` rc=255、`Stop-Process -Force` 假成功）
  ⇒ **杀不动就绝不重启、绝不跑 GPU**，停手上报。

## §4 本机固定读数（2026-12-15 实测，可直接引用）

| 项 | 值 | 取法 |
|---|---|---|
| `TdrDelay` / `TdrDdiDelay` | **60 / 60 都在**（防护开着） | §0 命令 |
| `FileSystem\LongPathsEnabled` | **1** | 同上 |
| `subst` / `net use` | 空（无短盘符映射） | `subst` |
| stdout 编码 | **cp1252** | `python -c` 打 `sys.stdout.encoding` |
| 文件系统编码 | utf-8 | 同上 |
| ConsoleCP / OEMCP | **437** | `kernel32.GetConsoleCP()` |
| ⇒ 凡非 ASCII 输出 | 必须先 `export PYTHONIOENCODING=utf-8` | COMMAND_MEMORY L96 同条 |
| `chcp` 在本 bash | **command not found** | 别用它量代码页，用上一行的 API 取法 |
| 8888 / 8188 | 8888←pid 94904；8188←pid 101332 | `netstat -ano` |
| 64462（PyCharm 桥） | **无 LISTEN** | 同上 ⇒ 该连接器当前不在跑 |
| 一次性 python 写法 | **落盘成 `.py` 再跑** | `python -c "…"` 里的反引号会被命令替换 |

## §5 长路径

`LongPathsEnabled=1` 已在 OS 层开启 ⇒ 日常读写不需要映射。
构建期（MSVC/CMake 深度 `node_modules`/`site-packages`）仍按 `WINDOWS_BUILD_KNOWLEDGE.md`：
用**受控 `subst` 短盘符**映射源码根，先确认盘符空闲，**不覆盖既有映射**，只删本轮自己建的。

## §6 转述未复核（引用时须标注）

- 进程总量：本轮不同时刻 791 / 801 / 886 / 916 都出现过 —— 抖动来自 agent 工具调用本身，**不是泄漏证据**。
- conhost 归属：**两个来源给出去向不同的数**。我这边 `diag-cmdline.py` 见 n=65 组的父名是
  `libtv-sidecar.exe`/`appshot_ba*`（命令行 `\??\C:\WINDOWS\system32\conhost.exe 0x4`），
  另有 n=25 组父名为 `node.exe`/`taskkill.exe`；G4 把 conhost 主体归给 Qoder 的 `cmd /c npx …` 与 taskkill churn。
  ⇒ **同一次采样内比大小才有意义，跨采样比总数无效**。要定责任方须同一轮同时取父名与命令行。
- `orphan-watchdog.stop`：脚本里是参数默认值 `'C:\Users\love\orphan-watchdog.stop'`（L43），
  实际启动命令是否传了别的 `-StopFile` **未核实**。
- `Get-ScheduledTask` 无输出：超时还是空结果，**未定性**。
