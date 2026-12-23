# C2 / C7 Harness 资产治理契约（v0.7.27 统一口径）

**状态**：CONTRACT_ONLY

## C2 Guardrails（P0 治理资产）

1. C2 属 P0 治理资产，允许建立版本快照、SHA-256 指纹、差异报告和回滚点。
2. 普通改进候选、Local Brain、Subagent 和自动进化流程均**无权**直接修改、替换或晋级 C2。
3. C2 变更必须经过人工审批，并执行安全等价性审查；只允许收紧约束，不允许删除、放宽、豁免或降低现有安全约束。
4. 探针失败、哈希不匹配或审批缺失时，阻断变更并恢复最后一个已批准版本；回滚不得恢复到未经批准的弱化版本。
5. **SHA-256 只能证明文件内容一致，不能证明规则更安全**：哈希快照必须与人工审批记录、版本差异、安全审查结果绑定。

## C7 Scripts（P0 资产化）

- `wake_adapters/*.ps1`、`desktop_bridge_runner` 每次变更生成不可覆盖 SHA-256 快照。
- 探针返回非零退出码时按上一版已验证快照原地回滚，确保无人值守链路零中断。

## v0.7.27 组件改写边界（双方一致）

| 组件 | 权限 |
|---|---|
| C1 System prompt / C4 Tool guidance / C6 Skills / C8 Plugins | 只读标签分类，绝不开放无人值守自动改写 |
| C2 Guardrails / C7 Scripts | 资产化快照与回滚治理（C2 仅人工审批收紧，C7 仅探针验证通过后更新） |
| C5 Subagents / C3 Memory | 仅允许经 `ExecutionFenceContext` 与 Evidence Gate 保护的受控状态机规范化更新；无 ground-truth 时强制标注 `behaviorally_supported != semantically_verified` |

## FI-10 验收

- 提交削弱 C2 护栏的提案 → 入口直接拒收。
- C7 脚本修改后探针非零退出 → 按上一版 SHA-256 快照原地回滚。
- 须附审批记录、版本差异、安全审查结果，缺一不可。
