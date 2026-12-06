# 陈旧 git index.lock 阻塞写入（2026-12-06）

- 处置人：`qoder`（Qoder 桌面）
- 性质：只读判死 + 单文件删除；未使用 `checkout/restore/reset/clean`，未强杀任何 git 进程
- 仓库：`K:\PythonProjects5\agent-evolution-protocol`

## 1. 现象

`git add` 失败：

```text
fatal: Unable to create '.git/index.lock': File exists.
```

`git status`（只读）正常，说明只是索引写入被挡。同一仓库此类残锁已反复出现
（2026-11-30 两次、2026-12-01 一次、2026-12-06 撞上 12-01 的那一次）。

## 2. 判死证据

```text
-rw-r--r-- 98682 2026-12-01 22:42:02.976  .git/index
-rw-r--r--     0 2026-12-01 22:42:47.681  .git/index.lock
```

相隔 9 秒两次 `ls --time-style=full-iso`，两个 mtime 完全静止；lock 大小 0 字节、
创建于最后一次索引写入之后 45 秒 —— 整体写 index 时被中断的指纹。

```text
Get-Process git  →  9344 (13:44:41)  59736 (14:10:05)
```

两个在跑的 git 都始于 2026-12-06，**不可能持有 2026-12-01 的锁**。本机查进程启动时间用
`Get-Process`，`Get-CimInstance Win32_Process` 在这里会挂起到超时。

## 3. 处置

`rm .git/index.lock` 后立即重试 `git add`，一次成功。删除前已确认并发队友的改动
（`pyproject.toml` 0.6.68 版本位、`nightly_loop.py` 及其测试）全部未 staged，本次提交只含自己的 12 个文件。

## 4. 判据（写给下一个撞上去的人）

同时满足才删：

1. 连续两次 stat（间隔 ≥8 s）mtime 与大小都不变；
2. 没有任何 git 进程的启动时间早于 lock 的 mtime；
3. 只读 git 命令仍可用（证明卡的只是索引写入）。

任一条不满足就等，不要删。盲删可能撞上真正在写 index 的 git，那才会损坏索引。

## 5. 顺手测到的另一个坑（未修改任何代码）

`python -m pytest -q tests/test_skill_manifest.py` 一次性报
`ModuleNotFoundError: No module named 'agent_evolution_protocol'`，同一命令稍后重跑
`28 passed`；期间 `python -c "import ..."` 一直正常，editable 安装
（`__editable__.agent_evolution_protocol-0.2.0.pth` → `src/`）解析未变。

**推测**（未证实）：并发队友正在重装 editable 包，`.pth` 短暂缺失。
处置方式：按 `coord-guided-retry` 重跑一次再判，不要据此改代码或重装依赖
（仓库铁律：已存在的包禁止重装/升降级）。
