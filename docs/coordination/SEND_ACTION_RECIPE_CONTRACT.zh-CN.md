# 不可变发送动作配方契约（`aep-send-action-recipe-v1`）

## 目标

桌面协作的不可逆边界不是“找到输入框”，而是实际把消息发到**正确原会话**。本契约把
发送控件变成一个可校验的、单次动作前必须重新验证的配方，消除：

- 用窗口标题或会话列表猜测原会话；
- 只按 `Send` / `发送` 文字扫描；
- 按钮没找到就隐式 `Enter`；
- 控件、模型、会话或 surface 变化后继续点击；
- “输入框有文字”被升级成消息已发送。

它是六段真人桌面验收的前置门，而非替代品：

```text
SESSION_LOCATED → INPUT_SUBMITTED → SEND_ACTION_EXECUTED → MESSAGE_VISIBLE → AGENT_ACK → TASK_RESULT_READBACK
```

当前实现只包含**无副作用**的 schema、profile 绑定和观测 attestation。它不打开客户端、
不聚焦、不输入、不点击、不按回车、不发送。现有 `uia3.py` 的真实发送路径仍待其 WIP
持有者或正式接手后接入本契约；因此本文件不能用来宣称已跑通真人桌面闭环。

## 配方的强制绑定

任一 recipe 必须同时固定：

1. 严格 profile：`require_strict_session_attestation=true`；
2. `agent`、非空的逻辑 `workspace_id`、`session_marker`、`session_provider`；
3. **完整正规化 profile**（包含 `workspace_id`、程序/窗口/可执行文件、transport、
   会话绑定和全部路由守卫）的 `profile_sha256`；
4. 当前 route calibration 的 `route_calibration_sha256`；
5. 校准 surface 的 `surface_sha256`；
6. `send_once=true`；
7. 要么一个唯一 UIA Button，要么明确的 `ENTER`，二者不能自动互相回退。

因此即使会话标题、模型和 route calibration 没变，只要目标工作区、客户端进程、窗口、
可执行文件或 transport 发生漂移，旧 recipe 也必须失效并重新校准。

`uia-button` 绑定控件的 `automation_id`、`control_type=Button`、`name`、`class_name` 与
归一化边界。纯图标按钮也必须保留 `name` 字段（可为空字符串），不能因为无文字而只靠
坐标。

`explicit-enter` 绑定 `control_type=Edit` 的 composer，同样绑定 surface 和边界，且
`key` 必须严格为 `ENTER`。它是一个单独校准的策略，绝不是 button 策略失败后的兜底。

## 数据结构

按钮配方的示意（摘要均为 `sha256:<64 hex>`，且最后的摘要覆盖除自身外的全部字段）：

```json
{
  "schema": "aep-send-action-recipe-v1",
  "agent": "qoder_cn",
  "workspace_id": "agent-evolution-protocol",
  "session_marker": "请加入项目协作区",
  "session_provider": "uia",
  "profile_sha256": "sha256:<...>",
  "route_calibration_sha256": "sha256:<...>",
  "surface_sha256": "sha256:<...>",
  "mechanism": "uia-button",
  "send_once": true,
  "calibrated_at": "2026-11-29T00:00:00+00:00",
  "button": {
    "automation_id": "send-message",
    "control_type": "Button",
    "name": "发送",
    "class_name": "Button",
    "normalized_bounds": {"left": 0.90, "top": 0.88, "right": 0.96, "bottom": 0.97}
  },
  "recipe_sha256": "sha256:<...>"
}
```

手工编造 JSON 不等于校准。只有从严格、同一原会话、同一模型、同一 surface 的只读观察
中得到控件证据，才可以由受控校准器生成 recipe。当前没有开放“从聊天文本自动生成配方”的
入口。

## 两步门控

1. **静态校验**：

   ```powershell
   & 'K:\PythonProjects5\agent-evolution-protocol\.tools\agent-runtime\Scripts\python.exe' -m agent_evolution_protocol --coord-root 'K:\PythonProjects5\agent-evolution-protocol\coordination' coord-desktop send-recipe-validate --profile-file 'K:\path\to\qoder_cn.json' --recipe-file 'K:\path\to\recipe.json'
   ```

   `RECIPE_VALID` 只说明 JSON 和 profile 绑定一致，仍然不是桌面写入授权。

2. **动作前 attestation**（待 UIA driver 接入）：重新观察同一窗口，确认会话、模型、
   surface digest 和控件精确匹配且候选数为 1。任何漂移、重复、缺失或 session lease 占用
   都返回 HOLD，且必须在输入前停止。

只有 attestation 成功后，执行器才允许做一次配方规定的动作，并持久化
`aep-send-action-execution-v1` receipt。receipt 必须绑定事件 ID、逻辑工作区、消息摘要、
recipe 摘要、发送前后 surface 摘要、实际控件机制，以及现有 session lease binding 的摘要；
动作次数必须严格为 1。随后必须从同一原会话的历史读到 event ID，才能记为
`MESSAGE_VISIBLE`。目标 Agent 的挑战回复才是 `AGENT_ACK`；
匹配的结果标记及工件路径读回才是 `TASK_RESULT_READBACK`。

## 常驻服务接线

`AEP-CoreHost` 不触碰桌面，只产生耐久订单、租约和审计。`AEP-DesktopHost` 才能消费
同时具备下列条件的订单：

- 新鲜、唯一的 DesktopHost 心跳与交互用户会话；
- 严格原会话 profile 与有效 route calibration；
- 未被占用的同会话 lease；
- 通过 schema 校验且刚完成观测 attestation 的 send recipe；
- 明确的单次消息事件与 ACK / result marker。

系统重启或任何一个阶段结果未知时，状态必须保持 `UNCERTAIN`，只允许同原会话回读
reconcile，禁止换客户端、换会话或盲按 Enter 重发。

## 当前状态与下一步

当前仓库中 qoder_cn 拥有严格会话 profile 和 route calibration，但尚未拥有被接入
`uia3.py` 的 send recipe；Qoder、WorkBuddy、CodeBuddy 等仍未具备同等级严格 profile。
所以 **没有厂商客户端可被报告为六段验收完成**。

下一次接手 UIA WIP 时，最小实现顺序是：

1. 在只读 calibration 中采集唯一发送控件并生成 recipe；
2. `uia3.deliver()` 在写入之前重新 attestation；
3. 删除 button → implicit Enter 的自动降级；
4. 仅在单次发送动作后发现原会话历史中同一 event ID 才写 `MESSAGE_VISIBLE`；
5. 把同会话 ACK 和结果回读写入 `desktop_acceptance` 的持久 manifest；
6. 每个厂商单独完成一次真人桌面验收后，再允许 DesktopHost dispatch 该厂商。

