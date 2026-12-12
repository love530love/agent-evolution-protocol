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

## 3. 三个入口

| 入口 | 性质 | 做什么 |
|---|---|---|
| `aep do record-route --to X` | **写** | 跑一次诊断，把卡点记下来，回报当前连击 |
| `aep do route-status --to X` | 只读 | 这条路线还值不值得走；耗尽即 `FAILED / ROUTE_EXHAUSTED` |
| `aep do fleet` | 只读 | 每行多两个字段：`route_strikes`、`route_exhausted` |

`record-route` **故意**和 `diagnose-delivery` 分开：后者是只读的，并且保持只读。在它上面加一个"有时会写"的开关，会让它声明的 `reads_only` 变成假话——而清单规则第 2 条禁止的正是这个。

`record-route` 写完会**从磁盘读回来比对指纹和时间戳**，而不是相信自己刚返回的值。一个相信自己返回值的记录器，会在 fsync 失败之后报告成功。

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
- **不猜**。适配器回执今天**不带**结构化卡点（实测：真实订单的 `receipt` 里有 `input_found`、`status`、`method`，没有 `why_not`/`blocking_check`），所以自动路径**不会**自己记指纹。目前唯一的写入者是 `record-route`，即**中枢或监督循环每轮对每个 agent 调一次**。这条写在这里，是因为"它应该会自动记"是一个很容易产生的误解。

## 6. 已知边界

- **谎报成本为零**：`record-route` 的诊断来自真实检查，但记录本身没有签名。同机改文件的人可以把指纹改成别的。
- **只覆盖三种 check**：presence / channel / cooldown。一个在 `input_found` 之后才出现的卡点（例如转写回读失败）不会形成指纹，因为 `diagnose-delivery` 不产那个 token。
- **`fleet` 的 `route_exhausted` 是读盘得到的**，不是当场算的——它说的是"上次记的时候耗尽了"，不是"现在耗尽了"。这一条没写进 `not_checked`，因为它属于同一份证据的两个时间点，而不是一个没看的维度。

## 7. 测试

`tests/test_route_ledger.py` **25 个**，分四组：

- **算术**（6）：三条耗尽、两条不耗尽、换卡点重置、成功打断、无指纹打断、空列表不耗尽。
- **指纹**（3）：两半必需、同一对稳定、分隔符防碰撞。
- **存储**（7）：无名拒绝、cleared 带卡点拒绝、未知 outcome 拒绝、空 agent 拒绝、封顶、损坏文件读成无历史、agent 名不能逃出目录。
- **闸门**（4）+ **动作**（4）：耗尽即 `ROUTE_EXHAUSTED` 不派工、两条仍派工、不误伤别的目标、清空后恢复派工；`record-route` 无目标即 REFUSED、`route-status` 无历史是 UNVERIFIED 而不是 OK、耗尽即 FAILED、目录如实声明哪个动词会写。
