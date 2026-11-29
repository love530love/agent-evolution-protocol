# Agent S PcTools 只读 UIA 适配器

状态：AEP v0.6.58 后的增量实现；本文件描述的是本机包的静态审计和
只读接入边界，不把它写成已经完成的原会话派工能力。

## 本机审计结论

已静态检查的包根目录：

    E:\Downloads\Compressed\AgentS-Windows-x64

包中存在 AgentS.Windows.exe 和 PcTools\pc.ps1。后者使用 Windows UI
Automation，并声明下列动词：

- 只读候选：apps；
- 需要 AEP 上层契约后才能考虑：tree、focus、click、type、key、open、
  screenshot。

脚本在启动时调用 SetProcessDPIAware，这对多 DPI 桌面是有益的；但它的
focus 只会取第一个标题匹配的窗口，type --enter 会立即回车，click 在
模式不可用时会回退到鼠标坐标。因此它本身不能证明工作区、原会话、发送
按钮、消息可见、ACK 或结果回读。

DeepSeekRuntime\this-pc.patch.yml 引用了由 AGENT_S_PC_URL 和
AGENT_S_PC_AUTHORIZATION 提供的 streamable HTTP MCP 连接。这只是运行时
配置引用，不是一个可被 AEP 静态登记的固定本地 MCP 服务。未经运行时、
认证和工具清单验证，AEP 不会把它当作可调用端点。

## 已接入的最小能力

新增 Python 模块：

    src/agent_evolution_protocol/coordination/agent_s_pc.py

它只支持两个阶段：

1. agent-s-inspect：校验包与 PcTools 静态契约，计算本地文件摘要，不启动
   Agent S，也不读取桌面；
2. agent-s-probe --apply：只调用 PcTools 的 apps，列出带主窗口的进程。
   此操作不 focus、不 tree、不 click、不 type、不 key、不 screenshot。

示例：

    aep --coord-root coordination coord-desktop agent-s-inspect --agent-s-root "E:\Downloads\Compressed\AgentS-Windows-x64"

    aep --coord-root coordination coord-desktop agent-s-probe --agent-s-root "E:\Downloads\Compressed\AgentS-Windows-x64"

    aep --coord-root coordination coord-desktop agent-s-probe --agent-s-root "E:\Downloads\Compressed\AgentS-Windows-x64" --apply

没有 --apply 时，第二条仅返回执行计划。命令强制解析并调用 pwsh.exe，
不回退到 powershell.exe。

所有输出明确保留：

- desktop_input_performed=false；
- message_visible=false；
- agent_ack=false；
- task_result_readback=false；
- delivery_verified=false。

所以 APPS_OBSERVED 只表示窗口列表被读取，绝不表示任何 Agent 已唤醒或
任何消息已送达。

## 下一阶段的严格接入条件

真实投递只能沿 AEP 既有链路推进：

    SESSION_LOCATED -> INPUT_SUBMITTED -> MESSAGE_VISIBLE -> AGENT_ACK
    -> TASK_RESULT_READBACK

在 Agent S 的 click/type/key 可被使用前，必须先实现并验收发送动作配方：

1. 绑定客户端、工作区、原会话和当前 UI 表面；
2. 校准唯一发送控件或显式 Enter 配方；
3. 投递前重新核验 AutomationId、控件类型、名称、类名与归一化边界；
4. 一次任务只允许一个已校准发送动作；
5. 发生缺失、歧义或表面漂移时，在输入前拒绝；
6. 发送后从同一原会话读回事件 ID，随后等待目标自己的 ACK 和任务结果。

当前 UIA3 主路径尚有未提交的定向改动，AEP 的 WIP 台账要求不覆盖它。因
此本适配器故意不绕过该路径、不执行任何写入动作，也不把视觉/窗口枚举
冒充为送达。

## 上游引用与许可证

- Agent S：<https://github.com/simular-ai/Agent-S>
- Agent S 的 S2 GUI 实现：<https://github.com/simular-ai/Agent-S/tree/main/gui_agents/s2>
- Agent S 许可证：<https://github.com/simular-ai/Agent-S/blob/main/LICENSE>
- CLI-Anything 方法论：<https://github.com/HKUDS/CLI-Anything/blob/main/cli-anything-plugin/HARNESS.md>

AEP 没有复制上述项目的源代码，也没有自动安装它们。这里吸收的是“真实
后端优先、先观察再变更、可复放轨迹与端到端验收”的方法；若未来复制
Apache-2.0 源码，会单独保留许可证、版权与改动说明。
