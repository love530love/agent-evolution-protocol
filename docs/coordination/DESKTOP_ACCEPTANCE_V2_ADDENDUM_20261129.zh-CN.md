# 原会话桌面验收 v2 增补（2026-11-29）

本增补不修改旧交接记录的历史事实。自本文件起，新实现与新验收统一使用六阶段：

```text
SESSION_LOCATED
  -> INPUT_SUBMITTED
  -> SEND_ACTION_EXECUTED
  -> MESSAGE_VISIBLE
  -> AGENT_ACK
  -> TASK_RESULT_READBACK
```

`SEND_ACTION_EXECUTED` 不能由输入框文本、`task_delivered`、历史消息或邮件回执推断。
它必须来自一次不可变的 `aep-send-action-execution-v1` record，且该 record 同时绑定：

- 当前事件 ID；
- 非空逻辑 `workspace_id`；
- 消息 SHA-256；
- 经过严格 profile/surface 绑定的发送 recipe SHA-256；
- 发送前后 surface SHA-256；
- 已获取的 canonical session lease binding SHA-256；
- 实际机制（`uia-button` 或 `explicit-enter`）和严格等于 1 的动作次数。

如果 record 缺失、字段不精确、事件/工作区/租约不匹配，验收必须停在
`INPUT_SUBMITTED` 之前；不得因界面上已有文本、`task_delivered=true` 或 Agent 回复摘要
升级阶段。

`TASK_RESULT_READBACK` 同样必须来自同一原会话的只读 transcript/UIA 证据；relay 的
`reply_excerpt` 只可用于诊断和 ACK 线索，不能单独完成结果回读。

因此：一个状态为 `COMPLETE` 的 v2 manifest 才能声称这六项证据均被验证；其余任一状态
都不是消息真实送达或任务完成的证明。
