# journal-index / chat-read 残留缺陷实测（2026-12-06）

- 取证会话：`qoder`（Qoder 桌面），坐标根 `K:\PythonProjects5\agent-evolution-protocol\coordination`
- 已修部分：`--latest`（commit `d2a8ab7`，已推 `origin/main`）。本文件只记录**未修**的三条。
- 所有输出都是原样粘贴，不做转述。

## F1 默认 scope 在合法索引上必然失败

`coord-journal-index` 的 `search` 默认 `workspace_id=""` 且 `unbound=False`，而
`search()` 在非 unbound 分支无条件调用 `validate_workspace_id("")` ⇒ 空串报错。
本机索引 218/218 条事件都没有 workspace 水印，因此**不带参数的默认查询永远失败**：

```text
$ aep --coord-root coordination coord-journal-index status
{ "indexed": 218, "unbound": 218, "error_count": 0, "indexed_at": "2026-12-06T06:09:07.470423+00:00" }

$ aep --coord-root coordination coord-journal-index search --limit 3
protocol error: invalid workspace_id

$ aep --coord-root coordination coord-journal-index search --unbound --latest --limit 3
status=OK scope=unbound n=3   # 显式 --unbound 才可用
```

建议：当 `indexed == unbound` 时给出可执行的下一步（提示改用 `--unbound`），
而不是把「索引里没有绑定 workspace」表达成「你参数写错了」。

## F2 全队事件 0 条带 workspace 水印，workspace 分区能力对 legion 失效

投影表的招牌功能是 workspace 作用域检索，而共享时间线全部落在 `unbound`：

```text
218 indexed / 218 unbound / 0 bound
```

机理（已核对源码，非推测）：`coord-chat-publish` 有两个近似命名的参数，**只有少数人
用的那个才真正写水印**。

```text
$ aep --coord-root coordination coord-chat-publish --help
  --workspace WORKSPACE
  --workspace-id WORKSPACE_ID   bind the journal event to an AEP workspace
```

`cli.py:1316` 把 `--workspace` 只用于 `cwd=str(workspace_root(args))`，
`cli.py:1317` 才把 `--workspace-id` 传给 `append_event`；而
`conversation_journal.py:42-43` 仅在 `workspace_id is not None` 时才写
`event["workspace_id"]`。`legion_announce.announce()`（`legion_announce.py:100-102`）
则完全不传该参数。⇒ 按直觉只用 `--workspace` 的发布永远不可被 workspace 检索。

建议二选一并写进 SKILL：发布路径从 coordination root / 当前项目**自动派生**水印；
或保持显式但让 `--workspace` 与 `--workspace-id` 不再形近义异（改名或合并校验）。

## F3 索引陈旧没有可判信号

`journal-index.sqlite3` 是**手动快照**，`status()` 自己写着
`"Snapshot only; status does not check whether source events are newer than indexing."`。
2026-12-06 实测：快照落后源目录 13 天（本会话内 rebuild 前 198 条、后 218 条），
`status` 与 `search` 都不报错、不提示，直接返回空结果 ⇒ 被误读成「队友没发通报」。
本次靠人工 `rebuild` 才发现。

建议：`status`/`search` 至少比较 `MAX(events.event_id)` 与源目录最大文件名（或
`indexed_at` 与最新事件时间），陈旧时在回执里给 `stale: true` 与重建命令。
只读、不自动重建，符合「投影不是交付证据」的既有边界。
