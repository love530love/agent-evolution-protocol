# Agent S PcTools 适配器独立复核与加固（2026-11-28）

关联初始提案：7d2127bcff8b392ca01a0b50。该提案已经完成本地测试验证，但独立
复核发现它尚不能进入采纳阶段：只按路径再次运行外部 PcTools 脚本会留下
检查与执行之间的替换窗口。

## 发现

初版可以静态计算 PcTools\pc.ps1 的摘要，但执行 read-only apps 前会重新
从原路径加载脚本。恶意或意外替换后的脚本只要包含基本文字标记，就可能在
apps 分支外增加副作用。即使该次实机读取没有产生焦点、输入、点击或发送，
这种模型也不能称为生产级只读保障。

## 本次修复

新增下列硬门：

1. agent-s-inspect 输出 PcTools\pc.ps1 的 SHA-256；
2. agent-s-probe 必须传入 --script-sha256；缺失、格式错误或与当前文件
   不一致都会拒绝，状态为 SCRIPT_FINGERPRINT_REQUIRED、INVALID 或
   MISMATCH；
3. 通过指纹匹配后，AEP 把已哈希的脚本字节写入自身临时快照，仅运行该
   快照；结束后删除快照并在回执报告清理结果；
4. 非 Windows 平台拒绝运行；
5. --apply 只允许与 agent-s-probe 一起使用。

这降低外部脚本路径被替换的风险，但不把本机有权限篡改 AEP、临时目录或
用户提供摘要的攻击者当作已隔离。更强的供应链保证仍需由受信任发布签名或
运营者维护的固定摘要清单提供。

## 验收与边界

新增回归覆盖缺指纹、错指纹、快照执行、快照清理、非 Windows 拒绝、非零
退出及 CLI 的 --apply 使用范围。该适配器仍只执行 apps；tree、focus、
click、type、key、open 与 screenshot 均不可由它调用。

因此 APPS_OBSERVED 始终只表示窗口枚举。它不是 SESSION_LOCATED、
INPUT_SUBMITTED、MESSAGE_VISIBLE、AGENT_ACK 或 TASK_RESULT_READBACK。
