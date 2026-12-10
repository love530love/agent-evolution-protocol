# 把 SASH 的双时间尺度记忆搬进 AEP

> 这份文档只回答一个问题：**Lumine2 的 SASH 上下文管理，哪一部分可以零运行时成本地搬进 AEP 的路由层？**
>
> 结论先说：搬的是**形状**，不是实现。上窗滑、下窗锯、写 checkpoint 那一刻是晋升边界——
> 这三条让"上下文有上限、时长没有上限"。但 AEP 的事件账本是只增不删的，
> 所以"清空下窗"必须翻译成"不再重复呈现"，而不是真的删。这是唯一一处不能照抄的地方。

---

## 1. 它修的是什么 bug（先说清，否则会被当成优化）

改动前，`analyze_route_state` 里是这样拿上下文的：

```python
# route_state.py:115（改动前）
summaries = [... for event in checkpoints[-3:]]
```

同一函数的返回值里，`events` 是**全量**读入的。于是路由同时犯了两个反向的错：

| 方向 | 症状 |
| --- | --- |
| 决策历史 | `checkpoints[-3:]` —— 早于最后 3 条的决策**直接消失**，agent 无法知道自己上周为什么那么做 |
| 原始事件 | `events` 全量返回 —— **没有任何上限**，跑得越久越大，且没有"该压缩了"的信号 |

一个丢历史、一个没边界。它们不是两个可以分别调参数的小问题：**任何只修一边的做法都会让另一边更糟**
（比如把 `-3` 改成 `-100`，历史回来了，上下文更没边了）。

SASH 给的正好是同时约束两边的形状。

---

## 2. SASH 的原始设计（参数从源码核实，不引用二手文章）

从 `sash/config.py` 直接读到的常量与注释：

| 设置 | 默认值 | 源码原话（摘） |
| --- | --- | --- |
| `REASONING_HISTORY_ROUNDS` | `15` | 上下文中保留的思考轮数 |
| `ACTION_WINDOW_FRAMES` | `120`（推理模式）/ `135`（`--no-reasoning`） | 保留的帧数，**包含当前帧** |
| `--force-thinking-steps` | `120` | "forces a thought after 119 consecutive turns without one; a thought or session reset restarts the count. Set it to `-1` to disable" |

还有一句容易被忽略但很关键：

> "matching `ACTION_WINDOW_FRAMES` gives pure sawtooth, no sliding"

即两个数相等时，下窗不需要滑动——它涨到满就被重置，纯粹锯齿。

结构：

```
        ┌─ 上窗：最多 15 个推理片段（滑动，最旧的滑出）
        │
  ──────┼──────────── 晋升边界 = 模型"思考"的那一步
        │
        └─ 下窗：最多 120 轮"画面-动作"（锯齿，涨满即清空）
```

- **晋升**：模型一思考，这一步就成为上窗的一个新片段，**下窗瞬间清空重置**。
- **强制**：连续 119 轮没思考，第 120 轮由服务端强制触发一次，保证下窗不溢出。
- **效果**：永远同时看到"最近 24 秒的完整细节 + 过去几分钟的关键决策"，而上下文总量有硬上限。

---

## 3. 映射到 AEP 的账本

| SASH | AEP 对应物 | 为什么成立 |
| --- | --- | --- |
| 上窗：15 个推理片段 | 最近 `episodes`（默认 15）条 `CHECKPOINT_WRITTEN` | checkpoint 就是"agent 停下来想清楚并落盘"的那一刻 |
| 下窗：120 轮画面-动作 | 最新 checkpoint **之后**的全部事件，截到 `frames`（默认 120） | 是"还没被总结过的原始动作" |
| 模型"思考" | **写 checkpoint 的那一刻** | 两者都是"把过程压成结论"的动作 |
| 下窗清空 | 已被最新 checkpoint 概括的事件**不再重复呈现** | 见 §5 第 1 条：不删，只是不再重复给 |
| 强制思考 | `should_promote` | 见 §5 第 3 条：触发点差一格，是故意的 |

---

## 4. 实现

`src/agent_evolution_protocol/route_state.py`：

```python
def memory_windows(events, *, task="", episodes=15, frames=120, force_after=120) -> dict:
```

纯函数：不改 `events`、不读盘、不碰时钟。返回：

| 字段 | 含义 |
| --- | --- |
| `upper` | 最近 `episodes` 条 checkpoint 事件（原样对象，未裁剪） |
| `lower` | 最新 checkpoint 之后的事件，截到 `frames` 条 |
| `promoted` | `len(upper)` |
| `frames_since_promotion` | 自最新 checkpoint 以来累计的事件数（**未截断**，用于判断是否该强制） |
| `should_promote` | `frames_since_promotion >= force_after` |
| `compressed` | 最新 checkpoint 之前、**不是 checkpoint** 的事件条数 —— 已经被它概括掉的那些 |
| `dropped_from_upper` | 因超过 `episodes` 而从 `upper` 滑出的 checkpoint 条数 |
| `budget` | `{"episodes", "frames", "force_after"}`，回显实际生效的预算 |

接线（`analyze_route_state`）：

```python
windows = memory_windows(events, task=task)          # route_state.py:145
...
summaries = [... for event in windows["upper"]]      # route_state.py:175（原 checkpoints[-3:]）
...
"memory": {"promoted": ..., "frames_since_promotion": ..., "should_promote": ...,
           "compressed": ..., "dropped_from_upper": ..., "budget": ..., "lower": ...}
```

**向后兼容性说明（不要当成无痛升级）。** `latest_checkpoints` 的**每一条 schema 没变**，
但条数从固定 3 变成最多 15。任何硬编码 `len(latest_checkpoints) == 3` 的消费者会看到变化。
这个变化是有意的——3 本身就是被修掉的那个 bug，把它当契约保住等于没修。

---

## 5. 三处**有意**的偏离（照抄会出错）

### 5.1 不删除事件，只停止重复呈现

SASH 的下窗是真的清空（它是推理时的 KV/上下文，清了就没了）。
AEP 的 `events.jsonl` 是**只增不删**的审计账本：`coord-reasoning`、`coord-status`、
回执对账、`*.superseded.json` 收敛都建立在"事件一旦写入就还在"之上。

所以这里的"清空"= **路由不再把已被 checkpoint 概括的事件重复塞进上下文**，
并用 `compressed` 把"这次省掉了多少条"显式报出来。

> 如果哪天有人把这里改成真删，坏掉的不会是性能，而是审计。

### 5.2 `frames` 数的是事件条数，不是毫秒

SASH 的 120 帧 = 24 秒，因为它的输入是固定 5 Hz 的画面。
AEP 没有固定 tick：一个 agent 可能 3 秒写 10 条事件，也可能 3 小时写 1 条。

所以 `frames=120` 是**形状**，不是时长。**不要把 120 读成"最近 24 秒"**，
也不要据此推断陈旧程度——陈旧判断有独立机制（`stale_after_seconds` / lease 过期），
两者不能互相替代。

### 5.3 `force_after` 与 `frames` 相等，但触发点比 SASH 晚一格

SASH 的原文是"119 轮没思考，第 120 轮强制"。
本实现的 `should_promote` 在 `frames_since_promotion >= 120` 时为真，即**累计满 120 条**才报。

这不是差一错误，是刻意的：`lower` 的截断是 `tail[-frames:]`，
所以第 **120** 条时下窗还完整、一条都没丢；第 **121** 条才会静默丢掉最旧的一条。
把信号放在 120，等于在"第一次真正丢东西之前"报一次警，留一格余量。

---

## 6. 测试

`tests/test_route_memory.py` —— **17 passed**，分 6 组：

| 组 | 覆盖 |
| --- | --- |
| `EmptyAndDegenerateTests` | 空账本、只有 checkpoint、`episodes=0` / `frames=0` 的退化参数 |
| `PromotionTests` | 晋升后下窗从新 checkpoint 之后开始、`promoted` 计数 |
| `UpperWindowTests` | 上窗滑动（超过 15 条时最旧的滑出）、`dropped_from_upper` |
| `ForcedPromotionTests` | `should_promote` 的边界（119 不报 / 120 报）、`force_after=0` 关闭 |
| `TaskScopingTests` | 只统计指定 `task_id` 的 checkpoint，别的任务不污染窗口 |
| `PurityTests` | 不改入参、不返回入参的别名、同一输入两次调用结果相等 |

`tests/test_route_state.py` 另有 5 条，验证接线后 `latest_checkpoints` 与 `memory` 键的形状。

---

## 7. 还没做的（别把这份文档读成"已完成"）

1. **`should_promote` 只是报告，没有自动落 checkpoint。** `commander.tick()` 不消费它，
   所以"该思考了"目前只有人（或读 `coord-status` 的 agent）能看到。
2. **`memory.lower` 没有喂给任何 prompt。** 它现在只出现在 `coord-status` 的输出里，
   还没有一条路径把它拼进 handoff / digest。
3. **只按 `task` 分窗，没有按 `agent`。** 多 agent 协作时，
   "这个 agent 自己的最近动作"和"这个任务的全部动作"是两个不同的窗，目前只有后者。
4. **没有做跨 checkpoint 的摘要压缩。** `compressed` 只报数字，不生成摘要文本——
   SASH 里这一步由模型自己做，AEP 目前没有对应的模型调用预算。

以上四条都不是"忘了"，是刻意留的边界：先把**形状**立住并且可测，再决定要不要往上加。
