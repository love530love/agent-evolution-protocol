# 托盘联动、标准投递桥接与零破坏冒烟演练（v0.7.25）

v0.7.25 不新增协议概念，只补齐 v0.7.24「已知边界」里影响 Windows 实机长期运行的
三项体验细节，并完成产品级收口：托盘 ↔ Supervisor 联动、标准桌面投递桥接参考实现、
零破坏全链路冒烟演练，以及 Supervisor 子进程日志大小轮转。

## 1. 托盘与 `coord-supervisor` 联动

脚本：`scripts/aep-tray.ps1`（ASCII-only）+ `scripts/aep-tray.strings.json`（中文 UI
字符串）；启动包装 `start-aep-tray.vbs` / `start-aep-tray.cmd` / `restart-aep-tray.cmd`
与 `aep.ps1` 透传入口保持既有契约不变。

- **读取状态**：`Get-AepPythonPath` 从 `runtime/python-runtime.json` 解析便携运行时，
  `Invoke-AepCli` 以隐藏窗口 + 8 秒硬超时调用
  `python -I -B -m agent_evolution_protocol --coord-root <coord> coord-supervisor status --json`；
  `Get-SupervisorStatus` 校验 `schema == aep-coord-supervisor-v1` 后交给
  `Get-SupervisorSummary` 汇总 `running` 与三组件 `alive`。
- **一键启动**：`Start-SupervisorProcess` 后台隐藏启动
  `coord-supervisor run --workspace <仓库>`（与 `aep.ps1` 同一套便携 Python）。
- **优雅停止**：菜单调用 `coord-supervisor stop --reason tray-stop`，写 `stop.json`，
  由运行中的 Supervisor 级联终止并清理子进程。
- **打开 Cockpit**：`Get-CockpitUrl` 取 `status --json` 的 `cockpit.url`（空则回退
  `http://127.0.0.1:8765/` 并补尾斜杠），`Start-Process` 用默认浏览器打开；页面内嵌
  本次随机 token，无需手工查找。`cockpit.enabled == false` 时给出提示。
- **状态显示**：菜单状态行、托盘 `ToolTip` 合并 `CORE_*` 与 `SUPERVISOR_*` 状态；
  双击弹窗显示三组件 `alive`、Cockpit URL 与 `token_hint`。
- **兼容性**：保留 `schtasks.exe /Query /TN $Name`（无 `Get-ScheduledTask`）、
  `CORE_HEALTHY`/`CORE_STALE`、心跳新鲜度与未来时钟判定、STA 检查、启动回执、
  `New-Object System.Drawing.Icon` 等既有静态契约。

## 2. Supervisor 子进程日志大小轮转

`coord_supervisor.py` 新增纯标准库实现：

- 常量：`LOG_MAX_BYTES = 5 * 1024 * 1024`、`LOG_BACKUPS = 3`；
- `rotate_log(path, *, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS) -> bool`：
  `stat().st_size >= max_bytes` 时删除最旧备份，把 `.1.log`→`.2.log`…顺延，再把
  `<stem>.log` 重命名为 `<stem>.1.log`；`backups=0` 时直接删除；文件缺失/不可读/是目录
  返回 `False` 不抛异常；
- `_start_component` 在打开日志追加句柄之前调用 `rotate_log`，失败也不阻断拉起。

效果：每个组件最多保留 `5MB × (1 活跃 + 3 备份)`，7×24 运行不会占满磁盘。

## 3. 标准桌面投递桥接

### 3.1 `coordination/desktop_bridge_runner.py`

`run_bridge(root, *, agent, text, marker="", window="", expected_hwnd=None, apply=False,
policy="smart", settle_seconds=0.6, approval_id="", task="", observer=..., focus=...,
clipboard=..., paste=..., send_key=..., sleep=..., platform=...)`

1. 用 `windows_observer` 采集 `before_probe`（只读）；
2. 强制 `safety_gate.evaluate_plan_step("type", {"text": text}, ...)`，受管策略只接受
   `smart` / `always`（拒绝 `turbo`）：
   - `deny` → `status=SAFETY_DENY`、`error=SAFETY_DENY:<reason>`，永不投递；
   - `confirm` → 生成 `aep-confirmation-block-v1`；`--apply` 时必须提供 `--approval-id`
     并通过 `approvals.consume_token` 一次性消费（校验 task/step/operation/rule），
     缺失、错作用域或重放都返回 `NEEDS_CONFIRMATION`；
3. 默认 `apply=False`（`--dry-run`）到此为止：不写剪贴板、不聚焦、不按键、不 sleep、
   不消费审批；返回 `status=DRY_RUN` 与 `planned` 列表；
4. `apply=True`：受控剪贴板写入 → 聚焦目标窗口 → `Ctrl+V` → `Enter` → settle 等待；
   任何驱动失败都 fail-closed（`CLIPBOARD_FAILED` / `FOCUS_FAILED` / `PASTE_FAILED`；
   `Enter` 失败保留 `dispatched=True` 与 `SEND_KEY_FAILED`）；
5. 采集 `after_probe`，用 `physical_delivery.build_receipt` 评级，输出单行 JSON：
   `before_probe` / `after_probe` / `marker` / `action` / `dispatched` / `error` /
   `expected_hwnd` / `delivery` / `safety` / `confirmation` / `approval_consumed`。

安全门判定的是**载荷文本**（包含终端窗口楼层、敏感字段、高风险动词）；`Ctrl+V`/`Enter`
是该已批准载荷的固定传输键，不单独触发二次确认，因此普通唤醒消息可以无人值守投递，
而终端窗口、密钥与危险文本仍会停下来等人批准。

### 3.2 `templates/wake_bridge_adapter.ps1`

复制到 `<COORD>/wake_adapters/<agent>.ps1` 即用：`-WakeFile` 必填，读取
`id`/`to`/`deliver_text`（缺省回退 `task`）/`window`/`expected_hwnd`，默认 marker 为
`AEP-WAKE-<id>`，通过 `ProcessStartInfo.ArgumentList` 安全传参调用
`coord-bridge-deliver --apply`（`-DryRun` 时 `--dry-run`），55 秒超时；
把子进程最后一行 JSON 原样打印到 stdout，`dispatched` 为真退出 0，否则退出 1；
任何解析/运行时错误都输出 `dispatched: false` 的结构化失败回执。

## 4. 零破坏冒烟演练 `aep coord-smoke-demo`

`coordination/smoke_demo.py` 的 `run_smoke(root=None, *, keep=False)`：

- 根目录隔离：默认 `tempfile.mkdtemp(prefix="aep-smoke-")` 并在结束时清理（`--keep`
  保留）；显式 `--coord-root` 只接受不存在或空目录，非空目录直接拒绝且不改动其中文件；
- 5 个阶段：角色池 → 用户指令 → 安全门/审批/一次性续跑 → 指挥官额度耗尽 failover →
  鲶鱼挑战 + 创造性破坏（`handoff.subagent_fanout.required == true`）；
- 输出 `aep-smoke-demo-v1` 报告（`ok`、`steps[]`、`summary`、`elapsed_ms`），文本模式为
  逐项 `[OK]/[FAIL]` 清单，`--json` 输出完整结构化结果；全程本地、无桌面输入、无子进程、
  无 sleep。

## 5. 测试与棘轮

- 新增测试：`tests/test_coord_supervisor_log_rotation.py`、
  `tests/test_desktop_bridge_runner.py`、`tests/test_smoke_demo.py`、
  `tests/test_aep_tray_supervisor_link.py`；
- 命令面：新增 `coord-bridge-deliver`、`coord-smoke-demo` 两条带完整说明的命令，
  同时为 8 条既有命令补 `description`；命令总数 141，有说明 105，未记录 36
  （`UNDOCUMENTED_CEILING` 44 → 36，吸收文档同步，`SKILL.md`/`skill-manifest.json` 重生成）。
