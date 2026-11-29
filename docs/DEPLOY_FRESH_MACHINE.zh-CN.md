# 新机器部署指南（clone 后照此操作）

这份文档给"在另一台机器上 clone 了本仓库、要完整跑起来"的人。核心原则：

- **路径全部相对仓库根**，不硬编码 `K:` 或其它盘符；
- **不偷偷提权**——装常驻服务需你本人点一次 UAC；
- **不用全局 Python**——所有依赖都装在项目自己的虚拟环境里；
- **分层安装**——核心必需与可选增强分开，GPU/模型可选的机器不必装。

---

## 0. 先体检：缺什么一目了然

```powershell
# 用仓库自带的可移植 Python（下面第 1 步装好后）
.\.tools\portable-python\python-3.13.12-win-amd64\python.exe -I -B -m agent_evolution_protocol coord-deploy-check --workspace .
```

输出是 JSON：`core_ready` / `optional_ready` 两个总开关，每个检查项带 `code` 和 `fix`（怎么补）。
**core 全绿 = 核心可用；optional 全绿 = 本地大脑 + 托盘常驻也齐了。**

---

## 1. 前置条件（系统级，需你手动装一次）

| 依赖 | 用途 | 必需性 | 安装 |
|---|---|---|---|
| **PowerShell 7** (`pwsh`) | 所有 `.ps1` 脚本都写 `#Requires -Version 7.0` | 必需 | `winget install Microsoft.PowerShell` 或官网 MSI。**Windows PowerShell 5.1 跑不了** |
| **Python 3.10+** | 仅用于引导创建 venv | 引导用 | 任意 CPython 3.10+，或用仓库可移植 Python 自举 |
| **Git + Git LFS** | 大文件/模型拉取 | 推荐 | `winget install Git.Git Git.GitLFS` |
| **NVIDIA 驱动** | 本地 Qwen 大脑需要 CUDA | 可选 | 有 RTX 显卡才需要，`nvidia-smi` 能跑即可 |

---

## 2. 依赖清单（分层，见 `requirements/`）

| 文件 | 装到哪 | 内容 | 何时需要 |
|---|---|---|---|
| `requirements/core.txt` | — | 空。核心只用 Python 标准库 | 总是（无需安装） |
| `requirements/runtime.txt` | `.tools/agent-runtime` | pytest/psutil/pywinauto/mcp/watchdog 等 | 核心能力运行时 |
| `requirements/local-brain.txt` | `.tools/qwen-venv` | torch 2.9.1+cu126 / transformers / accelerate | 本地 Qwen 大脑 |
| `requirements/test.txt` | 测试环境 | pytest / jsonschema | 跑测试时 |

⚠️ **不要把 `local-brain.txt` 直接 `pip install -r`**：CUDA torch 必须从 PyTorch 官方索引或阿里云 pytorch-wheels 镜像装，普通镜像的 cp313 wheel 是 CPU 版或缺 CUDA DLL（`import _C` 报 DLL 错）。具体命令见该文件内注释。

---

## 3. 一键部署脚本（Windows 版 `curl|bash`）

最简单的方式：**双击仓库根目录的 `deploy.cmd`**，菜单选档位即可，全程自动、幂等、写回执
`coordination/runtime/aep-deploy.receipt.json`：

| 选项 | 档位 | 内容 |
|---|---|---|
| 1 | `core` | 核心：可移植 Python + workspace 配置 + capability venv + bootstrap + doctor（**推荐起步**） |
| 2 | `brain` | 核心 + 校验本地 Qwen CUDA 大脑 |
| 3 | `all` | 核心 + 大脑 + 启动托盘控制器 |

也可命令行精确控制（PowerShell 7）：

```powershell
.\scripts\deploy-once.ps1 -Tier core -BootstrapPython <python3.10+路径>
```

**关于引导 Python**：仓库自带的便携 Python 是 `core-stdlib-only`，没有 `venv` 模块，所以创建
capability venv 需要一个**引导用 CPython 3.10+**，它**只用来建 venv**，之后所有工作都在项目 venv 内，
不违反"禁止全局 Python"。`deploy.cmd` 会自动找系统 `python.exe`，找不到会提示你指定路径。

脚本永不自我提权、不硬编码盘符、每步先验证再写，重复跑不会破坏已有环境。

### 手动分步部署（想完全掌控时）

所有命令在仓库根目录、PowerShell 7 里跑。

### 3.1 核心层（必需，无 GPU 也能跑）

```powershell
# a. 可移植 Python（带 SHA256 校验，下载自 python.org）
.\scripts\install-portable-python.ps1 -Install

# b. 工作区配置：从模板生成，保持相对路径
Copy-Item .aep\workspace.example.json .aep\workspace.json

# c. capability runtime（用系统 python 引导建 venv，之后全在 venv 内）
# 该脚本没有自定义 -Install 参数；它使用 PowerShell 的标准 ShouldProcess 参数。
.\scripts\install-capability-runtime.ps1 -Python python.exe -EnvironmentPath .\.tools\agent-runtime -Confirm:$false

# d. 初始化协作目录 + 体检
$py = ".\.tools\agent-runtime\Scripts\python.exe"
& $py -m agent_evolution_protocol --coord-root coordination coord-bootstrap
& $py -m agent_evolution_protocol --coord-root coordination doctor
```

跑完 `coord-deploy-check`，`core_ready` 应为 `true`。

### 3.2 可选增强 A：本地 Qwen 大脑（有 NVIDIA GPU 才装）

```powershell
# a. 下载模型（需 hf.exe；约 1.5GB）
.\scripts\install-model.ps1

# b. 建项目专用 venv 并装 CUDA torch（严格照 requirements/local-brain.txt 注释）
#    绝不用全局 python；大 wheel 安装加 $env:CODEBUDDY_SAFE_DELETE_ENABLED=0
# c. 验收（期望 11/11 passed, CUDA=True）
& .\.tools\qwen-venv\Scripts\python.exe .\.tools\verify_local_brain.py
```

### 3.3 可选增强 B：托盘 + 永远在线服务

```powershell
# a. 启动托盘（无黑窗，缩到右下角）
双击 start-aep-tray.vbs

# b. 装常驻服务（弹一次 UAC，点"是"）
双击 install-aep-service.cmd

# c. 看回执 + 验证心跳
Get-Content coordination\runtime\aep-service-install.receipt.json
& ".\.tools\agent-runtime\Scripts\python.exe" -m agent_evolution_protocol coord-collab-health --root coordination
#   hosts.core.health = FRESH, pid_alive = true 即成功
```

详见 `docs/AEP_SERVICE_INSTALL.zh-CN.md`。

---

## 4. 关闭 / 卸载

| 想做什么 | 操作 |
|---|---|
| 收起托盘图标（不停服务） | 托盘右键 → `退出托盘` |
| **停掉常驻服务** | 托盘右键 → `停止 / 卸载服务（需管理员）`；或 `Unregister-ScheduledTask -TaskName AEP-CoreHost -Confirm:$false` |
| 停用本地大脑 | 删 `.tools/qwen-venv` / `.models`（不影响核心） |

---

## 5. 为什么 clone 下来是"空"的

`.gitignore` 故意排除了运行时资产，它们**不进版本库**：

```
.tools/            # 可移植 Python、venv、torch（体积大、平台相关）
.models/           # 模型权重（~1.5GB）
.aep/workspace.json# 含本机绝对路径，模板是 workspace.example.json
/coordination/     # 本机协作状态
```

所以"clone 后要跑第 3 节的安装"是设计如此，不是缺文件。所有安装脚本都有 SHA256 校验或幂等检查，重复跑不会破坏已有环境。

---

## 6. 常见坑（本机实测）

- **`#Requires -Version 7.0` 报错**：用了 5.1 的 `powershell.exe`，必须用 `pwsh`。
- **torch `import _C` DLL 错**：装了普通镜像的 CPU/精简 wheel，换 PyTorch 官方 cu126 索引。
- **pip 装大 wheel 中途失败**：宿主 safe-delete bulk guard，装时设 `CODEBUDDY_SAFE_DELETE_ENABLED=0`（受控安装，非绕过安全边界）。
- **心跳报 READY 但进程早死**：旧版 `collab_health` 只看文件时间；现已加 PID 存活校验，用 `coord-collab-health` 复验。
- **workspace.json 指向旧机器**：新版 CLI 拒绝指向工作区外的绝对路径，用相对路径即可。
