# 路线耗尽：同一个卡点回来三次，就不是三次尝试

日期：2026-12-12　版本：v0.7.0　范围：`route_ledger`、`aep do record-route` / `route-status`、调度闸门

---

## 1. 它和冷却不是一回事

`target_cooldown` 问的是"这个目标最近是不是在失败"，它的处方是**等**。
这个模块问的是"**同一个卡点是不是原样回来了**"，它的处方不是等——时间不会修好一条路线：
心跳过期不会因为过了一小时而变新鲜，转写读不出来也不会因为再试一次而变得可读。处方是**换路**：换通道，或换人。

这两件事经常同时成立，但**理由不同**。冷却说"歇一会儿"，路线耗尽说"这条路已经证明不通了"。把它们合成一个计数器，就会在有人问"为什么不动"的时候给出错误答案。

## 2. 单位是指纹，不是文本

```
fingerprint = sha256(blocking_check + "\0" + why_not)[:16]
```

两半都是结构化 token，来自 `aep do diagnose-delivery`：`presence` / `PRESENCE_STALE`、`channel` / `INPUT_NOT_FOUND`。
所以"同一个卡点"是**字符串比较**，不是判断。

三条规定不肯让步：

1. **没有名字的卡点不记录。** 三个空 `why_not` 会互相相等，看起来和"重复"一模一样。`record` 直接拒绝。
2. **成功打断连击。** 打到对方就是这条路线能用的证据；能挺过一次成功的连击，是一个会撒谎的计数器。
3. **没有指纹的条目打断连击。** 旧版本写的条目不能拿去和前面比——那是猜。

两半都必须有：`PRESENCE_STALE` 单独不说是哪个 check 报的，`presence` 单独不说是怎么坏的。分隔符用 `\0` 而不是拼接，否则 `("ab","c")` 和 `("a","bc")` 会撞在一起（有测试钉这条）。

## 3. 四个入口

| 入口 | 性质 | 做什么 |
|---|---|---|
| `commander.tick()` | **自动写** | 本 tick 派过的订单，按最后一次尝试记一条；一次尝试只记一条 |
| `aep do record-route --to X` | **写** | 跑一次诊断，把卡点记下来，回报当前连击 |
| `aep do route-status --to X` | 只读 | 这条路线还值不值得走；耗尽即 `FAILED / ROUTE_EXHAUSTED` |
| `aep do fleet` | 只读 | 每行多两个字段：`route_strikes`、`route_exhausted` |

`record-route` **故意**和 `diagnose-delivery` 分开：后者是只读的，并且保持只读。在它上面加一个"有时会写"的开关，会让它声明的 `reads_only` 变成假话——而清单规则第 2 条禁止的正是这个。

`record-route` 写完会**从磁盘读回来比对指纹和时间戳**，而不是相信自己刚返回的值。一个相信自己返回值的记录器，会在 fsync 失败之后报告成功。

### 3.1 自动写入者只认结构性原因

`tick` 结束时对每个 `dispatched` 的订单调 `route_ledger.observe`，它只看**最后一条尝试的 `receipt.status`**，而且**只认一张白名单**：

```
EXECUTOR_TOO_LOW        UIPI：执行方根本够不到目标
SESSION_MARKER_MISSING  profile 里的 marker 是错的，同一个 profile 还会错
DISPATCH_ERROR          适配器抛了，传输本身坏了
NO_WINDOW / WINDOW_NOT_FOUND   profile 已经解析不到窗口
```

`blocking_check` 统一记作 `dispatch`——它是第四个要看的地方，和 `presence`/`channel`/`cooldown` 需要不同的修法。

**为什么不记"任何失败"**：大多数失败说的是**订单**，不是**路线**。`EXPIRED` 是截止时间到了，`INSTRUCTION_REVISION_SUPERSEDED` 是任务文本变了，`STALE_IMPROVEMENT_STAGE` 是提案推进了。把这些记成路线卡点，会因为一个订单超时就把整个 agent 从全队里摘掉——那正是让 `0 of 20 reachable` 变得不可读的同一种塌缩。`AGENT_BUSY` 同理不记：那是冷却的问题，处方是**等**。

**一次尝试只记一条。** 每个 tick 都会看它派过的订单，所以没有这条，一个停在卡点上的订单会每 tick 写一条同样的记录，三个 tick 后"耗尽"——**把时钟走动报成路线耗尽**，正好是这个模块存在要消除的混淆。身份是「订单 id + 尝试自己的时间戳」。

**在循环之后记，不在循环里记。** 一个 tick 依据它**开始时**读到的状态做决定，这是冷却和闸门已经在遵守的同一条规则。中途写会让结论取决于订单被遍历的顺序，而顺序不是关于任何订单的事实。

## 4. 闸门：自动调度停，人不拦

`commander.tick()` 里，冷却判断之后加了一道：

```
held_by: "ROUTE_EXHAUSTED"
blocking_check / why_not / strikes / since
```

和冷却完全对称：**只挡自动 tick，不挡人的显式派工**。读过结论还要发的人，是在行使调度器没有的判断力。

实测（本机，同一目标连记三次）：

```
$ aep do record-route --to qoder --brief     # 第 1 次
blocked: presence / PRESENCE_STALE; 1 of 3 identical.
$ ...                                        # 第 2 次
blocked: presence / PRESENCE_STALE; 2 of 3 identical.
$ ...                                        # 第 3 次
blocked: presence / PRESENCE_STALE; 3 of 3 identical.
Next: this route is exhausted: presence / PRESENCE_STALE has come back 3 times
unchanged. Change the channel or change the agent; retrying it again will fail
the same way

$ aep do route-status --to qoder --brief
route-status: did not happen -- ROUTE_EXHAUSTED. 3 of 3 identical (presence /
PRESENCE_STALE).

$ aep do fleet --brief
fleet: done, and checked. 0 of 20 reachable; 1 route-exhausted.
Next: change the route for qoder; the same blocker has come back unchanged
```

## 5. 它是什么，不是什么

- **是**一个**派生计数器**，每个 agent 封顶 50 条（`MAX_ENTRIES`）。封顶是刻意的：监督循环可能每 tick 写一次，不封顶的追加文件在这个位置会填满磁盘。
- **不是**证据。证据在 commander 账本里。删掉 `route_ledger/` 只会让闸门暂时失效，不会抹掉任何发生过的事——这也是它敢封顶的原因。
- **不猜**。适配器回执**不带** `why_not`/`blocking_check` 这样的诊断 token（实测：真实订单的 `receipt` 里有 `input_found`、`status`、`method`），所以自动路径读的是 `receipt.status` 这张白名单，而不是"猜一个卡点"。**白名单之外的一律不记**，宁可少记也不误记——一个记错方向的计数器比没有计数器更糟，因为它会带着人往错的地方修。
- **自动覆盖的是派工阶段，不是全部。** `presence` / `channel` 这类卡点没有对应的回执状态，仍然只能由 `record-route` 写。所以今天有两个写入者，不是一个：`tick` 管它自己派过的东西，中枢每轮对每个 agent 再跑一次 `record-route`。**"它会自动记"这句话现在只对一半成立，写在这里是因为另一半很容易被当成已经做了。**

## 6. 已知边界

- **谎报成本为零**：`record-route` 的诊断来自真实检查，但记录本身没有签名。同机改文件的人可以把指纹改成别的。
- **自动写入者只覆盖白名单里的五种状态**：`presence` / `channel` / `cooldown` 这三类卡点不会由 `tick` 产生，仍然靠 `record-route`。一个在 `input_found` 之后才出现的卡点（例如转写回读失败）两边都覆盖不到，因为它不产 `status` 也不产 `why_not`。
- **`fleet` 的 `route_exhausted` 是读盘得到的**，不是当场算的——它说的是"上次记的时候耗尽了"，不是"现在耗尽了"。这一条没写进 `not_checked`，因为它属于同一份证据的两个时间点，而不是一个没看的维度。
- **`EXECUTOR_TOO_LOW` 的订单会因此更早停下。** 这个状态本来被排除在自动续跑预算之外（它证明"什么都没输入"，等一个人是错的响应），所以它会一直重试到 `expires_at`。现在三次之后闸门就接管：订单停在 `ROUTE_EXHAUSTED`，并指名卡点，而不是继续烧尝试次数。这是行为改变，是想要的改变，但它确实改变了现有订单的寿命。

## 7. 测试

`tests/test_route_ledger.py` **34 个**，分五组：

- **算术**（6）：三条耗尽、两条不耗尽、换卡点重置、成功打断、无指纹打断、空列表不耗尽。
- **指纹**（3）：两半必需、同一对稳定、分隔符防碰撞。
- **存储**（7）：无名拒绝、cleared 带卡点拒绝、未知 outcome 拒绝、空 agent 拒绝、封顶、损坏文件读成无历史、agent 名不能逃出目录。
- **闸门**（4）+ **动作**（4）：耗尽即 `ROUTE_EXHAUSTED` 不派工、两条仍派工、不误伤别的目标、清空后恢复派工；`record-route` 无目标即 REFUSED、`route-status` 无历史是 UNVERIFIED 而不是 OK、耗尽即 FAILED、目录如实声明哪个动词会写。
- **自动写入**（9）：结构性原因被记下、同一尝试看两次只记一条、三条不同尝试耗尽、订单级失败（EXPIRED）不记、`AGENT_BUSY` 不记、无名尝试被忽略而不是报错、打到 agent 清空连击、一次真实 tick 会把它派工的结果记下来、派工循环之外到达的 ACK 也会清空连击。
